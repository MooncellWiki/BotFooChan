"""SuperAgent 调度器（Dispatcher）、Watchdog 巡检、交付闭环与实时事件总线。

核心特性（吸收 Super-110 经验并用 pydantic-ai 2.79 原生能力实现）：
- 每个运行中 Worker 绑定在独立 ``asyncio.Task`` 与 ``AgentRun`` 上，
  群内插话绝不打断 Worker；
- 运行中向 Worker 补充指令走 ``AgentRun.enqueue(msg, priority="asap")``；
- 取消走 ``AgentRun.cancel()``，捕获 ``RunCancelled`` 并把 ``all_messages()`` 落库，
  后续 ``retry`` 可无损冷续原上下文（并走 1 个专供人工推进的保留槽）；
- 预算用 ``UsageLimits(request_limit=...)``，不做墙钟粗暴砍单；
- Watchdog 独立时钟巡检：只标记/提醒卡顿、统一交付已完工/待审批票据
  （并尊重 QQ 5 分钟被动窗口）。
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
from typing import Any, Literal

from nonebot import get_driver, logger, require
from nonebot_plugin_orm import get_session
from pydantic_ai.exceptions import (
    ModelHTTPError,
    ModelRequestRejectedError,
    RunCancelled,
    UsageLimitExceeded,
)
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.run import AgentRun
from pydantic_ai.usage import UsageLimits
from sqlalchemy import select

require("nonebot_plugin_apscheduler")
from nonebot_plugin_apscheduler import scheduler

from src.providers.chat_history import recorder
from src.providers.llm.chat import render_chat
from src.providers.llm.text import has_display_math, has_markdown_table, strip_markdown
from src.providers.llm.transcript import AnswerSection
from src.providers.mediawiki import get_site_config
from src.providers.settings import on_change

from . import board, codex_runner, delivery, gateway, rules
from .config import resolve_worker_endpoint, runtime_config, use_codex_backend
from .diff_card import render_draft_card
from .models import AgentTicket, AgentTicketReport
from .pool import WorkerPool
from .stage import STAGE_LABELS
from .worker import WorkerOutcome, build_worker_agent


@dataclass
class _ActiveWorker:
    ticket_id: int
    task: asyncio.Task[None]
    backend: Literal["codex", "pydantic_ai"] = "pydantic_ai"
    run: AgentRun[None, str] | None = None
    pending_tells: list[str] = field(default_factory=list)
    used_reserved_slot: bool = False
    cancel_requested: bool = False
    restart_for_tell: bool = False


class TicketEventBus:
    """供 WebUI SSE 使用的轻量进程内事件广播。"""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def publish(self, event: str, ticket_id: int | None = None) -> None:
        payload = {
            "event": event,
            "ticket_id": ticket_id,
            "at": datetime.now(UTC).isoformat(),
        }
        for queue in list(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
        self._subscribers.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self._subscribers.discard(queue)


def _extract_step_trace(node: Any) -> list[dict[str, Any]]:
    """从 pydantic-ai iter 节点里抽出工具调用摘要，供 peek 与 WebUI 展示。"""
    resp = getattr(node, "model_response", None)
    if not isinstance(resp, ModelResponse):
        return []
    now = datetime.now(UTC).isoformat()
    entries: list[dict[str, Any]] = []
    for part in resp.parts:
        if isinstance(part, ToolCallPart):
            args_preview = (
                part.args
                if isinstance(part.args, str)
                else json.dumps(part.args, ensure_ascii=False)
            )
            entries.append(
                {
                    "at": now,
                    "tool": part.tool_name,
                    "args": args_preview[:240],
                }
            )
    return entries


def _is_unsupported_temperature_error(exc: BaseException) -> bool:
    if not isinstance(exc, ModelRequestRejectedError | ModelHTTPError):
        return False
    msg = str(exc).lower()
    return "temperature" in msg and ("unsupported" in msg or "not supported" in msg)


class Dispatcher:
    def __init__(self) -> None:
        self.pool = WorkerPool(max_workers=runtime_config.max_workers)
        self.events = TicketEventBus()
        self._active: dict[int, _ActiveWorker] = {}
        self._delivering: set[int] = set()
        self._fallback_model: str | None = None

    def set_fallback_model(self, alias: str | None) -> None:
        self._fallback_model = alias

    def is_running(self, ticket_id: int) -> bool:
        active = self._active.get(ticket_id)
        return active is not None and not active.task.done()

    def pool_status(self) -> dict[str, int]:
        return {
            "max_workers": self.pool.max_workers,
            "active": self.pool.active_count,
            "queued": self.pool.queued_count,
        }

    async def dispatch(
        self,
        *,
        scope_id: str,
        adapter: str,
        bot_id: str,
        target_json: dict[str, Any],
        requester_id: str,
        requester_name: str,
        title: str,
        goal: str,
        context_text: str = "",
        site: str | None = None,
        priority: str = "normal",
        trigger_msg_id: str | None = None,
    ) -> AgentTicket:
        """创建票据并异步排进 WorkerPool。"""
        if resolve_worker_endpoint(self._fallback_model) is None:
            raise RuntimeError("尚未配置 Wiki Worker 或对话模型，无法派发后台任务")

        workspace = await board.get_workspace(scope_id)
        chosen_site = site
        if (
            not chosen_site
            and workspace
            and workspace.default_site in {"mooncell", "prts"}
        ):
            chosen_site = workspace.default_site

        ticket = await board.create_ticket(
            scope_id=scope_id,
            adapter=adapter,
            bot_id=bot_id,
            target_json=target_json,
            requester_id=requester_id,
            requester_name=requester_name,
            title=title,
            goal=goal,
            context_text=context_text,
            site=chosen_site,
            priority=priority,
            trigger_msg_id=trigger_msg_id,
        )
        self._spawn(ticket.id, from_person=False, resume_instruction=None)
        self.events.publish("dispatched", ticket.id)
        return ticket

    async def tell(self, ticket_id: int, message: str, *, actor: str = "user") -> str:
        """给运行中 Worker 注入补充指令；若已暂停/等待回复/待审则自动冷续重改。"""
        text = message.strip()
        if not text:
            return "补充内容不能为空。"

        if (
            active := self._active.get(ticket_id)
        ) is not None and not active.task.done():
            injected = f"【来自上级/管理员({actor})的补充指示】\n{text}"
            if active.backend == "codex":
                active.pending_tells.append(injected)
                active.restart_for_tell = True
                await codex_runner.cancel_codex_ticket(ticket_id)
            elif active.run is not None:
                try:
                    active.run.enqueue(injected, priority="asap")
                except Exception:
                    active.pending_tells.append(injected)
            else:
                active.pending_tells.append(injected)
            await board.add_report(
                ticket_id, kind="note", summary=f"补充指示：{text}", actor=actor
            )
            self.events.publish("tell", ticket_id)
            return f"已把补充指示投递给正在运行的工单 #{ticket_id}，会在下一步生效。"

        # 非运行中：直接冷续原会话
        await self.retry(ticket_id, instruction=text, actor=actor)
        return f"工单 #{ticket_id} 已带新指示重新拉起（使用人工保留槽优先调度）。"

    async def cancel(
        self, ticket_id: int, *, reason: str = "由用户取消", actor: str = "user"
    ) -> bool:
        """取消票据（保留历史上下文，后续仍可 retry 接续）。"""
        bundle = await board.get_ticket_bundle(ticket_id)
        if bundle is None:
            return False

        if (
            active := self._active.get(ticket_id)
        ) is not None and not active.task.done():
            active.cancel_requested = True
            active.restart_for_tell = False
            if active.backend == "codex":
                await codex_runner.cancel_codex_ticket(ticket_id)
            elif active.run is not None:
                try:
                    active.run.cancel()
                except Exception:
                    active.task.cancel()
            else:
                active.task.cancel()

        async with get_session() as session:
            ticket = await session.get(AgentTicket, ticket_id)
            if ticket is None:
                return False
            ticket.status = "ended"
            ticket.assignment = "ended"
            ticket.outcome = "cancelled"
            ticket.ended_reason = reason
            ticket.ended_at = datetime.now(UTC)
            ticket.delivered = True
            ticket.stalled = False
            ticket.revision += 1
            session.add(
                AgentTicketReport(
                    ticket_id=ticket_id,
                    kind="note",
                    actor=actor,
                    summary=f"工单已取消：{reason}（如需继续可用 retry 接续）",
                )
            )
            await session.commit()

        self.events.publish("cancelled", ticket_id)
        return True

    async def retry(
        self,
        ticket_id: int,
        *,
        instruction: str | None = None,
        actor: str = "user",
    ) -> AgentTicket:
        """接续一张已结束、被取消、卡住、编辑冲突或待重改的票据（保留原历史与草稿）。"""
        if resolve_worker_endpoint(self._fallback_model) is None:
            raise RuntimeError("尚未配置 Wiki Worker 或对话模型")
        if self.is_running(ticket_id):
            raise RuntimeError(f"工单 #{ticket_id} 正在运行中，请直接用 tell 补充指示")

        async with get_session() as session:
            ticket = await session.get(AgentTicket, ticket_id)
            if ticket is None:
                raise LookupError(f"工单 #{ticket_id} 不存在")
            ticket.status = "open"
            ticket.assignment = "queued"
            ticket.outcome = None
            ticket.ended_reason = None
            ticket.ended_at = None
            ticket.stalled = False
            ticket.delivered = False
            ticket.revision += 1
            session.add(
                AgentTicketReport(
                    ticket_id=ticket_id,
                    kind="progress",
                    actor=actor,
                    summary=(
                        f"接续工单并附修改意见：{instruction}"
                        if instruction
                        else "重新接续执行该工单"
                    ),
                )
            )
            await session.commit()
            await session.refresh(ticket)

        self._spawn(ticket_id, from_person=True, resume_instruction=instruction)
        self.events.publish("retried", ticket_id)
        return ticket

    async def peek(self, ticket_id: int) -> dict[str, Any]:
        """查看票据最近的 Worker 工具调用轨迹与实时状态。"""
        bundle = await board.get_ticket_bundle(ticket_id)
        if bundle is None:
            raise LookupError(f"工单 #{ticket_id} 不存在")
        t = bundle.ticket
        return {
            "ticket_id": t.id,
            "title": t.title,
            "stage": bundle.stage,
            "stage_label": STAGE_LABELS[bundle.stage],
            "site": t.site,
            "step_cursor": t.worker_step_cursor,
            "stalled": t.stalled,
            "last_step_at": t.last_step_at.isoformat() if t.last_step_at else None,
            "recent_trace": t.worker_trace[-12:],
            "recent_reports": [
                {
                    "kind": r.kind,
                    "actor": r.actor,
                    "summary": r.summary,
                    "question": r.question,
                    "at": r.created_at.isoformat(),
                }
                for r in bundle.reports[-6:]
            ],
            "drafts": [
                {
                    "draft_id": d.id,
                    "site": d.site,
                    "page_title": d.page_title,
                    "status": d.status,
                    "added": d.added_lines,
                    "removed": d.removed_lines,
                    "parse_ok": d.parse_ok,
                    "lua_errors": d.lua_errors,
                    "sandbox_url": d.sandbox_url,
                    "committed_url": d.committed_url,
                }
                for d in bundle.drafts
            ],
        }

    def _spawn(
        self,
        ticket_id: int,
        *,
        from_person: bool,
        resume_instruction: str | None,
    ) -> None:
        task = asyncio.create_task(
            self._run_worker(
                ticket_id,
                from_person=from_person,
                resume_instruction=resume_instruction,
            ),
            name=f"wiki-worker-{ticket_id}",
        )
        self._active[ticket_id] = _ActiveWorker(ticket_id=ticket_id, task=task)

    async def _run_worker(
        self,
        ticket_id: int,
        *,
        from_person: bool,
        resume_instruction: str | None,
    ) -> None:
        active = self._active.get(ticket_id)
        used_reserved = False
        acquired = False
        try:
            bundle = await board.get_ticket_bundle(ticket_id)
            if bundle is None or bundle.ticket.status == "ended":
                return

            used_reserved = await self.pool.acquire(
                priority=bundle.ticket.priority, from_person=from_person
            )
            acquired = True
            if active is not None:
                active.used_reserved_slot = used_reserved

            # 再次确认排队期间没有被取消
            bundle = await board.get_ticket_bundle(ticket_id)
            if bundle is None or bundle.ticket.status == "ended":
                return
            ticket = bundle.ticket

            endpoint = resolve_worker_endpoint(self._fallback_model)
            if endpoint is None:
                await board.add_report(
                    ticket_id,
                    kind="failed",
                    summary="未配置可用的 Worker 模型",
                    outcome="failed",
                    mark_undelivered=True,
                )
                return

            workspace = await board.get_workspace(ticket.scope_id)
            l1_index = await rules.format_l1_index(ticket.site)
            extra_instructions = workspace.extra_instructions if workspace else ""

            # 标记开始运行
            async with get_session() as session:
                db_t = await session.get(AgentTicket, ticket_id)
                if db_t is None or db_t.status == "ended":
                    return
                db_t.assignment = "running"
                db_t.stalled = False
                db_t.last_step_at = datetime.now(UTC)
                db_t.revision += 1
                await session.commit()
            self.events.publish("running", ticket_id)

            if use_codex_backend():
                if active is not None:
                    active.backend = "codex"
                await self._run_codex_worker(
                    ticket=ticket,
                    endpoint=endpoint,
                    l1_index=l1_index,
                    workspace_extra_instructions=extra_instructions,
                    resume_instruction=resume_instruction,
                    active=active,
                )
                return

            worker_agent, outcome = build_worker_agent(
                endpoint,
                ticket_id=ticket_id,
                default_site=ticket.site,
                l1_rules_index=l1_index,
                workspace_extra_instructions=extra_instructions,
            )

            history: list[ModelMessage] | None = None
            if ticket.worker_messages_json:
                try:
                    history = list(
                        ModelMessagesTypeAdapter.validate_json(
                            ticket.worker_messages_json
                        )
                    )
                except Exception as e:
                    logger.opt(exception=e).warning(
                        f"工单 #{ticket_id} 历史消息反序列化失败，退回全新上下文"
                    )
                    history = None

            if history is not None:
                prompt = (
                    f"【接续/修改要求】\n{resume_instruction}"
                    if resume_instruction
                    else (
                        "请继续完成该票据尚未完成的工作；如发生编辑冲突，请先重新"
                        "读取页面最新源码并基于最新版合并后再调用 submit_wiki_draft。"
                    )
                )
            else:
                prompt_parts = [f"【任务目标】\n{ticket.goal}"]
                if ticket.context_text:
                    prompt_parts.append(f"【群聊上下文】\n{ticket.context_text}")
                prompt_parts.append(
                    f"【发起人】{ticket.requester_name}({ticket.requester_id})"
                )
                prompt = "\n\n".join(prompt_parts)

            trace = list(ticket.worker_trace[-20:])
            step_cursor = ticket.worker_step_cursor
            final_messages_json: str | None = None
            last_messages_json: str | None = None
            final_output_text = ""

            try:
                for attempt in range(2):
                    include_temp = attempt == 0
                    try:
                        async with worker_agent.iter(
                            prompt,
                            message_history=history,
                            model_settings=runtime_config.worker_model_settings(
                                include_temperature=include_temp
                            ),
                            usage_limits=UsageLimits(
                                request_limit=runtime_config.worker_request_limit
                            ),
                        ) as run:
                            if active is not None:
                                active.run = run
                                while active.pending_tells:
                                    run.enqueue(
                                        active.pending_tells.pop(0), priority="asap"
                                    )

                            async for node in run:
                                step_cursor += 1
                                step_entries = _extract_step_trace(node)
                                if step_entries:
                                    trace = (trace + step_entries)[-30:]
                                last_messages_json = run.all_messages_json().decode(
                                    "utf-8"
                                )
                                async with get_session() as session:
                                    db_t = await session.get(AgentTicket, ticket_id)
                                    if db_t is not None:
                                        db_t.worker_step_cursor = step_cursor
                                        db_t.last_step_at = datetime.now(UTC)
                                        db_t.stalled = False
                                        if step_entries:
                                            db_t.worker_trace = trace
                                        await session.commit()
                                if step_entries:
                                    self.events.publish("step", ticket_id)

                            final_messages_json = run.all_messages_json().decode(
                                "utf-8"
                            )
                            if run.result is not None:
                                final_output_text = str(run.result.output or "").strip()
                        break
                    except (ModelRequestRejectedError, ModelHTTPError) as e:
                        if (
                            attempt == 0
                            and runtime_config.worker_temperature is not None
                            and _is_unsupported_temperature_error(e)
                        ):
                            logger.warning(
                                f"工单 #{ticket_id} 模型不支持 temperature 参数，"
                                "自动去掉 temperature 重试"
                            )
                            continue
                        raise

            except RunCancelled as exc:
                saved = ModelMessagesTypeAdapter.dump_json(exc.all_messages()).decode(
                    "utf-8"
                )
                async with get_session() as session:
                    db_t = await session.get(AgentTicket, ticket_id)
                    if db_t is not None:
                        db_t.worker_messages_json = saved
                        db_t.assignment = "ended"
                        db_t.stalled = False
                        db_t.revision += 1
                        await session.commit()
                self.events.publish("cancelled", ticket_id)
                return
            except UsageLimitExceeded:
                logger.warning(f"工单 #{ticket_id} 达到步数预算上限")
                await board.add_report(
                    ticket_id,
                    kind="blocked",
                    summary=(
                        f"已达单轮最大步数上限"
                        f"（{runtime_config.worker_request_limit} 步），"
                        "已保留阶段进展。"
                    ),
                    question=(
                        "是否需要继续推进（回复「继续」/ retry 可增加预算续跑），"
                        "还是先看当前结果？"
                    ),
                    outcome="blocked",
                    mark_undelivered=True,
                )
                async with get_session() as session:
                    db_t = await session.get(AgentTicket, ticket_id)
                    if db_t is not None:
                        db_t.assignment = "idle"
                        db_t.stalled = False
                        db_t.worker_trace = trace
                        saved_json = final_messages_json or last_messages_json
                        if saved_json:
                            db_t.worker_messages_json = saved_json
                        db_t.revision += 1
                        await session.commit()
                self.events.publish("blocked", ticket_id)
                await self.try_deliver_ticket(ticket_id)
                return
            except Exception as e:
                logger.opt(exception=e).error(f"工单 #{ticket_id} Worker 执行异常")
                await board.add_report(
                    ticket_id,
                    kind="failed",
                    summary=f"执行出错：{type(e).__name__}: {e}",
                    outcome="failed",
                    mark_undelivered=True,
                )
                async with get_session() as session:
                    db_t = await session.get(AgentTicket, ticket_id)
                    if db_t is not None:
                        db_t.assignment = "idle"
                        db_t.stalled = False
                        db_t.worker_trace = trace
                        if last_messages_json:
                            db_t.worker_messages_json = last_messages_json
                        db_t.revision += 1
                        await session.commit()
                self.events.publish("failed", ticket_id)
                await self.try_deliver_ticket(ticket_id)
                return

            # 正常退出：兜底确保一定有终端报告
            if not outcome.reported_ready and not outcome.reported_blocked_question:
                fallback_summary = final_output_text or (
                    f"已生成 {len(outcome.submitted_draft_ids)} 份 Wiki 编辑草稿，"
                    "等待管理员审批。"
                    if outcome.submitted_draft_ids
                    else "任务已完成。"
                )
                await board.add_report(
                    ticket_id,
                    kind="ready",
                    summary=fallback_summary,
                    outcome="waiting_approval"
                    if outcome.submitted_draft_ids
                    else "ready",
                    mark_undelivered=True,
                )

            async with get_session() as session:
                db_t = await session.get(AgentTicket, ticket_id)
                if db_t is not None and db_t.status != "ended":
                    db_t.assignment = "idle"
                    db_t.stalled = False
                    db_t.worker_trace = trace
                    db_t.worker_messages_json = final_messages_json
                    if outcome.submitted_draft_ids and db_t.outcome != "blocked":
                        db_t.outcome = "waiting_approval"
                    elif outcome.reported_blocked_question:
                        db_t.outcome = "blocked"
                    else:
                        db_t.outcome = "ready"
                    db_t.delivered = False
                    db_t.revision += 1
                    await session.commit()

            self.events.publish("settled", ticket_id)
            await self.try_deliver_ticket(ticket_id)

        finally:
            self._active.pop(ticket_id, None)
            if acquired:
                self.pool.release(used_reserved=used_reserved)

    async def _run_codex_worker(
        self,
        *,
        ticket: AgentTicket,
        endpoint: Any,
        l1_index: str,
        workspace_extra_instructions: str,
        resume_instruction: str | None,
        active: _ActiveWorker | None,
    ) -> None:
        """在隔离 Codex Sidecar 容器内执行票据，支持取消、超时冷续与运行中 tell。"""
        ticket_id = ticket.id
        outcome = WorkerOutcome()

        fresh_parts = [f"【任务目标】\n{ticket.goal}"]
        if ticket.context_text:
            fresh_parts.append(f"【群聊上下文】\n{ticket.context_text}")
        fresh_parts.append(f"【发起人】{ticket.requester_name}({ticket.requester_id})")
        if resume_instruction:
            fresh_parts.append(f"【补充/修改要求】\n{resume_instruction}")
        fresh_prompt = "\n\n".join(fresh_parts)

        if ticket.codex_thread_id:
            turn_prompt = (
                f"【接续/修改要求】\n{resume_instruction}"
                if resume_instruction
                else (
                    "请继续完成该票据尚未完成的工作；若发生编辑冲突，请先用 "
                    "wiki-mw get 重新拉取页面最新源码并基于最新版重新生成局部改动，"
                    "再调用 wiki-draft submit。"
                )
            )
        else:
            turn_prompt = fresh_prompt

        trace = list(ticket.worker_trace[-25:])
        step_cursor = ticket.worker_step_cursor
        final_output_text = ""

        async def _on_thread_started(tid: str) -> None:
            ticket.codex_thread_id = tid
            async with get_session() as session:
                db_t = await session.get(AgentTicket, ticket_id)
                if db_t is not None:
                    db_t.codex_thread_id = tid
                    await session.commit()

        async def _on_step(
            updated_trace: list[dict[str, Any]], updated_cursor: int
        ) -> None:
            nonlocal trace, step_cursor
            trace = updated_trace
            step_cursor = updated_cursor
            async with get_session() as session:
                db_t = await session.get(AgentTicket, ticket_id)
                if db_t is not None:
                    db_t.worker_step_cursor = step_cursor
                    db_t.last_step_at = datetime.now(UTC)
                    db_t.stalled = False
                    db_t.worker_trace = trace
                    await session.commit()
            self.events.publish("step", ticket_id)

        try:
            while True:
                if active is not None and active.pending_tells:
                    injected = "\n\n".join(active.pending_tells)
                    active.pending_tells.clear()
                    active.restart_for_tell = False
                    if ticket.codex_thread_id:
                        turn_prompt = injected
                    else:
                        turn_prompt = f"{turn_prompt}\n\n{injected}"

                res = await codex_runner.run_codex_ticket(
                    ticket=ticket,
                    endpoint=endpoint,
                    prompt=turn_prompt,
                    fresh_fallback_prompt=fresh_prompt,
                    l1_rules_index=l1_index,
                    workspace_extra_instructions=workspace_extra_instructions,
                    outcome=outcome,
                    initial_trace=trace,
                    initial_step_cursor=step_cursor,
                    on_thread_started=_on_thread_started,
                    on_step=_on_step,
                )
                trace = res.trace
                step_cursor = res.step_cursor
                if res.thread_id:
                    ticket.codex_thread_id = res.thread_id
                if res.final_output:
                    final_output_text = res.final_output

                # 运行中收到 tell 注入：若未被用户显式取消，立刻用同一 thread_id 续跑
                if (
                    active is not None
                    and active.pending_tells
                    and not active.cancel_requested
                ):
                    active.restart_for_tell = False
                    injected = "\n\n".join(active.pending_tells)
                    active.pending_tells.clear()
                    turn_prompt = injected
                    fresh_prompt = f"{fresh_prompt}\n\n{injected}"
                    outcome.reported_ready = None
                    outcome.reported_blocked_summary = None
                    outcome.reported_blocked_question = None
                    continue

                if res.cancelled or (active is not None and active.cancel_requested):
                    async with get_session() as session:
                        db_t = await session.get(AgentTicket, ticket_id)
                        if db_t is not None:
                            db_t.assignment = "ended"
                            db_t.stalled = False
                            db_t.worker_trace = trace
                            if res.thread_id:
                                db_t.codex_thread_id = res.thread_id
                            db_t.revision += 1
                            await session.commit()
                    self.events.publish("cancelled", ticket_id)
                    return

                if res.timed_out:
                    logger.warning(f"工单 #{ticket_id} Codex 容器执行超时")
                    await board.add_report(
                        ticket_id,
                        kind="blocked",
                        summary=(
                            f"Codex 单轮超时（{runtime_config.codex_run_timeout}s），"
                            "已保留容器工作区文件与会话线程。"
                        ),
                        question=(
                            "是否继续推进（回复「继续」或 retry 可续跑原线程），"
                            "还是先看当前进展？"
                        ),
                        outcome="blocked",
                        mark_undelivered=True,
                    )
                    async with get_session() as session:
                        db_t = await session.get(AgentTicket, ticket_id)
                        if db_t is not None:
                            db_t.assignment = "idle"
                            db_t.stalled = False
                            db_t.worker_trace = trace
                            if res.thread_id:
                                db_t.codex_thread_id = res.thread_id
                            db_t.revision += 1
                            await session.commit()
                    self.events.publish("blocked", ticket_id)
                    await self.try_deliver_ticket(ticket_id)
                    return

                if res.error:
                    logger.error(f"工单 #{ticket_id} Codex 执行失败：{res.error}")
                    await board.add_report(
                        ticket_id,
                        kind="failed",
                        summary=f"Codex 执行出错：{res.error}",
                        outcome="failed",
                        mark_undelivered=True,
                    )
                    async with get_session() as session:
                        db_t = await session.get(AgentTicket, ticket_id)
                        if db_t is not None:
                            db_t.assignment = "idle"
                            db_t.stalled = False
                            db_t.worker_trace = trace
                            if res.thread_id:
                                db_t.codex_thread_id = res.thread_id
                            db_t.revision += 1
                            await session.commit()
                    self.events.publish("failed", ticket_id)
                    await self.try_deliver_ticket(ticket_id)
                    return

                break
        except asyncio.CancelledError:
            await codex_runner.cancel_codex_ticket(ticket_id)
            raise
        except Exception as e:
            logger.opt(exception=e).error(f"工单 #{ticket_id} Codex 调度异常")
            await board.add_report(
                ticket_id,
                kind="failed",
                summary=f"Codex 容器调度异常：{type(e).__name__}: {e}",
                outcome="failed",
                mark_undelivered=True,
            )
            async with get_session() as session:
                db_t = await session.get(AgentTicket, ticket_id)
                if db_t is not None:
                    db_t.assignment = "idle"
                    db_t.stalled = False
                    db_t.worker_trace = trace
                    db_t.revision += 1
                    await session.commit()
            self.events.publish("failed", ticket_id)
            await self.try_deliver_ticket(ticket_id)
            return

        # 正常退出：兜底确保一定有终端报告
        if not outcome.reported_ready and not outcome.reported_blocked_question:
            fallback_summary = final_output_text or (
                f"已生成 {len(outcome.submitted_draft_ids)} 份 Wiki 编辑草稿，"
                "等待管理员审批。"
                if outcome.submitted_draft_ids
                else "任务已完成。"
            )
            await board.add_report(
                ticket_id,
                kind="ready",
                summary=fallback_summary,
                outcome="waiting_approval" if outcome.submitted_draft_ids else "ready",
                mark_undelivered=True,
            )

        async with get_session() as session:
            db_t = await session.get(AgentTicket, ticket_id)
            if db_t is not None and db_t.status != "ended":
                db_t.assignment = "idle"
                db_t.stalled = False
                db_t.worker_trace = trace
                if ticket.codex_thread_id:
                    db_t.codex_thread_id = ticket.codex_thread_id
                if outcome.submitted_draft_ids and db_t.outcome != "blocked":
                    db_t.outcome = "waiting_approval"
                elif outcome.reported_blocked_question:
                    db_t.outcome = "blocked"
                else:
                    db_t.outcome = "ready"
                db_t.delivered = False
                db_t.revision += 1
                await session.commit()

        self.events.publish("settled", ticket_id)
        await self.try_deliver_ticket(ticket_id)

    async def try_deliver_ticket(self, ticket_id: int) -> bool:
        """把已完成 / 待审批 / 卡住等人的票据结果投递到原聊天会话。"""
        if ticket_id in self._delivering:
            return False
        self._delivering.add(ticket_id)
        try:
            bundle = await board.get_ticket_bundle(ticket_id)
            if bundle is None:
                return False
            t = bundle.ticket
            if t.delivered or t.status == "ended":
                return False
            if bundle.stage not in {
                "waiting_approval",
                "waiting_answer",
                "ready_to_deliver",
                "failed",
            }:
                return False

            workspace = await board.get_workspace(t.scope_id)
            allow_proactive = (
                workspace.allow_proactive_notify if workspace is not None else False
            )
            latest = bundle.reports[-1] if bundle.reports else None

            image_bytes: bytes | None = None
            text_message: str | None = None

            if bundle.stage == "waiting_approval":
                pending = [
                    d for d in bundle.drafts if d.status in {"pending", "conflict"}
                ]
                if pending:
                    first = pending[-1]
                    try:
                        site_label = get_site_config(first.site).name
                    except KeyError:
                        site_label = first.site.upper()
                    try:
                        image_bytes = await render_draft_card(
                            t, first, site_label=site_label
                        )
                    except Exception as e:
                        logger.opt(exception=e).warning(
                            f"工单 #{t.id} Diff 卡片渲染失败，退回纯文本"
                        )
                    extra_pages = (
                        f"（本工单共 {len(pending)} 份待审草稿）"
                        if len(pending) > 1
                        else ""
                    )
                    summary_line = latest.summary[:240] if latest else t.title
                    text_message = (
                        f"工单 #{t.id} 已生成 [{site_label}]《{first.page_title}》"
                        f"编辑草稿（+{first.added_lines}/-{first.removed_lines}）"
                        f"{extra_pages}\n{summary_line}\n"
                        "管理员可引用本消息回复「批准」直接写入，"
                        "回复修改意见让下属重改，或到后台审阅。"
                    )
            elif bundle.stage == "waiting_answer":
                q = latest.question if latest and latest.question else "需要补充说明"
                summary_line = latest.summary if latest else ""
                text_message = (
                    f"工单 #{t.id}（{t.title}）需要拍板/补充信息：\n"
                    f"{summary_line}\n问题：{q}\n"
                    f"直接引用本消息回复，或 @我 说「#{t.id} ...」即可继续。"
                )
            elif bundle.stage == "failed":
                summary_line = latest.summary if latest else "未知错误"
                text_message = (
                    f"工单 #{t.id}（{t.title}）执行失败：{summary_line}\n"
                    f"如需重试，请 @我 说「重试 #{t.id}」。"
                )
            else:  # ready_to_deliver（只读调研/核对结论）
                body = latest.summary if latest else "任务已完成。"
                cleaned_body = strip_markdown(body) or body
                needs_fold = (
                    len(cleaned_body) > 1200
                    or has_markdown_table(body)
                    or has_display_math(body)
                )
                if needs_fold:
                    try:
                        rendered = await render_chat(
                            [AnswerSection(f"### 工单 #{t.id} · {t.title}\n\n{body}")],
                            fallback=body,
                        )
                        image_bytes = rendered.data
                        text_message = f"工单 #{t.id}（{t.title}）已完成，结果见附图。"
                    except Exception as e:
                        logger.opt(exception=e).warning(
                            "工单结果渲染图片失败，改发文本"
                        )
                        text_message = (
                            f"工单 #{t.id}（{t.title}）完成：\n{cleaned_body}"
                        )
                else:
                    text_message = f"工单 #{t.id}（{t.title}）：\n{cleaned_body}"

            receipt = await delivery.deliver_to_scope(
                t.scope_id,
                bot_id=t.bot_id,
                target_json=t.target_json,
                text=text_message,
                image_bytes=image_bytes,
                allow_proactive=allow_proactive,
            )
            if not receipt.delivered:
                logger.debug(
                    f"工单 #{t.id} 暂缓投递（{receipt.deferred_reason}），"
                    "待后台或下次对话交付"
                )
                return False

            await board.mark_delivered(
                t.id,
                ref_id=receipt.ref_id,
                end_if_readonly=(bundle.stage == "ready_to_deliver"),
            )
            if text_message:
                recorder.record_self(
                    t.scope_id,
                    "Wiki 助手",
                    text_message,
                    t.bot_id,
                    message_id=receipt.ref_id,
                    ref_id=receipt.ref_id,
                )
            self.events.publish("delivered", t.id)
            return True
        finally:
            self._delivering.discard(ticket_id)

    async def watchdog_sweep(self) -> None:
        """独立巡检：检查运行中 Worker 卡顿、重试待交付票据（只提醒，不强杀）。"""
        now = datetime.now(UTC)
        stall_sec = runtime_config.worker_stall_timeout_sec

        async with get_session() as session:
            open_tickets = list(
                (
                    await session.scalars(
                        select(AgentTicket).where(AgentTicket.status == "open")
                    )
                ).all()
            )
            to_deliver: list[int] = []
            for t in open_tickets:
                if t.assignment == "running":
                    if not self.is_running(t.id):
                        t.assignment = "idle"
                        t.revision += 1
                        continue
                    if (
                        t.last_step_at is not None
                        and not t.stalled
                        and (now - t.last_step_at.replace(tzinfo=UTC)).total_seconds()
                        > stall_sec
                    ):
                        t.stalled = True
                        t.revision += 1
                        session.add(
                            AgentTicketReport(
                                ticket_id=t.id,
                                kind="note",
                                actor="watchdog",
                                summary=(
                                    f"已超过 {stall_sec} 秒无新工具步进，可能卡住"
                                    "（未强制中断，可用 peek 查看或 cancel 取消）。"
                                ),
                            )
                        )
                        self.events.publish("stalled", t.id)
                elif not t.delivered and t.outcome in {
                    "ready",
                    "waiting_approval",
                    "blocked",
                    "failed",
                }:
                    to_deliver.append(t.id)
            await session.commit()

        for tid in to_deliver:
            await self.try_deliver_ticket(tid)

    async def recover_on_startup(self) -> None:
        """进程重启后将残留的 running/queued 票据平滑置为 idle，便于手动 retry。"""
        async with get_session() as session:
            stale = list(
                (
                    await session.scalars(
                        select(AgentTicket).where(
                            AgentTicket.status == "open",
                            AgentTicket.assignment.in_(["running", "queued"]),
                        )
                    )
                ).all()
            )
            for t in stale:
                t.assignment = "idle"
                t.stalled = False
                t.revision += 1
                session.add(
                    AgentTicketReport(
                        ticket_id=t.id,
                        kind="note",
                        actor="watchdog",
                        summary=(
                            "进程重启，任务已暂停并保留进度，"
                            "回复「重试」或用 retry 可继续。"
                        ),
                    )
                )
            if stale:
                await session.commit()
                logger.info(
                    f"启动恢复：已将 {len(stale)} 张未完成工单平滑置为可接续状态"
                )


dispatcher = Dispatcher()


@on_change("agent_runtime")
def _sync_pool(_old: object, _new: object) -> None:
    dispatcher.pool.set_max_workers(runtime_config.max_workers)


@get_driver().on_startup
async def _startup_runtime() -> None:
    gateway.install_gateway()
    try:
        await dispatcher.recover_on_startup()
    except Exception as e:
        logger.opt(exception=e).warning(
            "SuperAgent 启动恢复跳过（可能尚未完成建表迁移）"
        )

    if scheduler.get_job("agent_runtime_watchdog") is None:
        scheduler.add_job(
            dispatcher.watchdog_sweep,
            "interval",
            seconds=runtime_config.watchdog_interval_sec,
            id="agent_runtime_watchdog",
            max_instances=1,
            coalesce=True,
        )


def format_pending_delivery_hint(bundles: list[board.TicketBundle]) -> str:
    """QQ 被动窗口过期导致有结果暂未发群时，拼进下次 Super 提示词顺带交付。"""
    pending = [
        b
        for b in bundles
        if b.ticket.status == "open"
        and not b.ticket.delivered
        and b.stage
        in {"waiting_approval", "waiting_answer", "ready_to_deliver", "failed"}
    ]
    if not pending:
        return ""
    lines = [
        "【以下本群后台工单已产出结果，因超出被动回复窗口尚未发群，请顺带交付给群友】"
    ]
    for b in pending:
        latest = b.reports[-1] if b.reports else None
        lines.append(
            f"- 工单 #{b.ticket.id}（{b.ticket.title}）[{STAGE_LABELS[b.stage]}]："
            f"{latest.summary if latest else ''}"
        )
    return "\n".join(lines)


def build_message_history_snippet(messages_json: str | None) -> list[dict[str, str]]:
    """把 Worker 持久化的消息历史压成便于后台排查的文本片段。"""
    if not messages_json:
        return []
    try:
        msgs = ModelMessagesTypeAdapter.validate_json(messages_json)
    except Exception:
        return []
    out: list[dict[str, str]] = []
    for m in msgs[-12:]:
        if isinstance(m, ModelRequest):
            texts = [
                str(p.content)[:300] for p in m.parts if isinstance(p, UserPromptPart)
            ]
            if texts:
                out.append({"role": "user", "text": "\n".join(texts)})
        elif isinstance(m, ModelResponse):
            calls = [p.tool_name for p in m.parts if isinstance(p, ToolCallPart)]
            if calls:
                out.append({"role": "assistant_tools", "text": ", ".join(calls)})
    return out
