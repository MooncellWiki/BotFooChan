"""SuperAgent 调度器（Dispatcher）、Watchdog 巡检、交付闭环与实时事件总线。

核心特性：
- 每个运行中 Worker 绑定在独立 ``asyncio.Task`` 与隔离的 Pi Sidecar 容器会话上，
  群内插话绝不打断 Worker；
- 运行中向 Worker 补充指令会终止当前轮并携带 ``pi_session_id`` 无缝续跑；
- 取消会终止容器内进程组并保留 ``pi_session_id`` 与工作区文件，后续 ``retry``
  可无损冷续原上下文（并走 1 个专供人工推进的保留槽）；
- Watchdog 独立时钟巡检：只标记/提醒卡顿、统一交付已完工/待审批票据
  （并尊重 QQ 5 分钟被动窗口）。
"""

import asyncio
from collections.abc import AsyncIterator
import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
import secrets
from typing import Any, Literal, cast

from nonebot import get_driver, logger, require
from nonebot_plugin_orm import get_session
from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult

require("nonebot_plugin_apscheduler")
from nonebot_plugin_apscheduler import scheduler

from src.providers.chat_history import recorder
from src.providers.llm.chat import render_chat
from src.providers.llm.text import has_display_math, has_markdown_table, strip_markdown
from src.providers.llm.transcript import AnswerSection
from src.providers.mediawiki import get_site_config
from src.providers.settings import on_change

from . import board, delivery, gateway, pi_runner, rules
from .config import (
    resolve_worker_endpoint,
    resolved_pi_runner_url,
    runtime_config,
)
from .diff_card import render_draft_card
from .gateway import WorkerOutcome
from .models import AgentTicket, AgentTicketReport
from .pool import WorkerPool
from .stage import STAGE_LABELS


@dataclass
class _ActiveWorker:
    ticket_id: int
    task: asyncio.Task[None]
    run_id: str = field(default_factory=lambda: secrets.token_hex(8))
    state: Literal["queued", "running", "settling"] = "queued"
    pending_tells: list[str] = field(default_factory=list)
    used_reserved_slot: bool = False
    cancel_requested: bool = False
    gateway_token: str | None = None
    interrupt_event: asyncio.Event = field(default_factory=asyncio.Event)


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


def _latest_report_for_stage(
    reports: list[AgentTicketReport], stage: str
) -> AgentTicketReport | None:
    """按工单当前阶段挑选对应的终端报告，避免后到的 note 覆盖交付正文。"""
    if not reports:
        return None
    preferred: dict[str, set[str]] = {
        "waiting_answer": {"blocked"},
        "failed": {"failed"},
        "ready_to_deliver": {"ready"},
        "waiting_approval": {"ready", "draft"},
    }
    kinds = preferred.get(stage)
    if kinds:
        for report in reversed(reports):
            if report.kind in kinds:
                return report
    return reports[-1]


class Dispatcher:
    def __init__(self) -> None:
        self.pool = WorkerPool(max_workers=runtime_config.max_workers)
        self.events = TicketEventBus()
        self._active: dict[int, _ActiveWorker] = {}
        self._ticket_locks: dict[int, asyncio.Lock] = {}
        self._delivering: set[int] = set()
        self._fallback_model: str | None = None

    def _ticket_lock(self, ticket_id: int) -> asyncio.Lock:
        lock = self._ticket_locks.get(ticket_id)
        if lock is None:
            lock = asyncio.Lock()
            self._ticket_locks[ticket_id] = lock
        return lock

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
        if resolved_pi_runner_url() is None:
            raise RuntimeError(
                "尚未配置 Pi Sidecar 地址（PI_RUNNER_URL），无法派发后台任务"
            )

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

        async with self._ticket_lock(ticket_id):
            active = self._active.get(ticket_id)
            if (
                active is not None
                and not active.task.done()
                and active.state != "settling"
                and not active.cancel_requested
            ):
                injected = f"【来自上级/管理员({actor})的补充指示】\n{text}"
                active.pending_tells.append(injected)
                if active.state == "running":
                    target_run_id = active.run_id
                    target_event = active.interrupt_event
                    if active.gateway_token:
                        gateway.revoke_ticket_session(active.gateway_token)
                    found = await pi_runner.cancel_pi_ticket(
                        ticket_id, run_id=target_run_id
                    )
                    if not found and active.run_id == target_run_id:
                        target_event.set()
                await board.add_report(
                    ticket_id, kind="note", summary=f"补充指示：{text}", actor=actor
                )
                self.events.publish("tell", ticket_id)
                return (
                    f"已把补充指示投递给正在运行的工单 #{ticket_id}，"
                    "将在中断当前轮后带新指示续跑。"
                )

            if active is not None and not active.task.done():
                # 正在收尾落库/取消结算：保护后台结算任务不被取消，同时透传调用方取消
                try:
                    await asyncio.shield(active.task)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass

            await self._retry_locked(ticket_id, instruction=text, actor=actor)
            return f"工单 #{ticket_id} 已带新指示重新拉起（使用人工保留槽优先调度）。"

    async def cancel(
        self, ticket_id: int, *, reason: str = "由用户取消", actor: str = "user"
    ) -> bool:
        """取消票据（保留历史上下文，后续仍可 retry 接续）。"""
        async with self._ticket_lock(ticket_id):
            bundle = await board.get_ticket_bundle(ticket_id)
            if bundle is None:
                return False

            if (
                active := self._active.get(ticket_id)
            ) is not None and not active.task.done():
                active.cancel_requested = True
                if active.gateway_token:
                    gateway.revoke_ticket_session(active.gateway_token)
                active.interrupt_event.set()
                if active.state == "running":
                    await pi_runner.cancel_pi_ticket(ticket_id, run_id=active.run_id)
                elif active.state == "queued":
                    active.task.cancel()

            async with get_session() as session:
                result = cast(
                    "CursorResult[Any]",
                    await session.execute(
                        update(AgentTicket)
                        .where(AgentTicket.id == ticket_id)
                        .values(
                            status="ended",
                            assignment="ended",
                            outcome="cancelled",
                            ended_reason=reason,
                            ended_at=datetime.now(UTC),
                            delivered=True,
                            stalled=False,
                            revision=AgentTicket.revision + 1,
                        )
                    ),
                )
                if not result.rowcount:
                    await session.rollback()
                    return False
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
        async with self._ticket_lock(ticket_id):
            return await self._retry_locked(
                ticket_id, instruction=instruction, actor=actor
            )

    async def _retry_locked(
        self,
        ticket_id: int,
        *,
        instruction: str | None = None,
        actor: str = "user",
    ) -> AgentTicket:
        if resolve_worker_endpoint(self._fallback_model) is None:
            raise RuntimeError("尚未配置 Wiki Worker 或对话模型")
        if resolved_pi_runner_url() is None:
            raise RuntimeError("尚未配置 Pi Sidecar 地址（PI_RUNNER_URL）")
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
                with contextlib.suppress(board.TicketClosedError, LookupError):
                    await board.add_report(
                        ticket_id,
                        kind="failed",
                        summary="未配置可用的 Worker 模型",
                        outcome="failed",
                        mark_undelivered=True,
                        require_open=True,
                    )
                return

            workspace = await board.get_workspace(ticket.scope_id)
            l1_index = await rules.format_l1_index(ticket.site)
            extra_instructions = workspace.extra_instructions if workspace else ""

            # 标记开始运行（原子条件更新，避免覆盖并发取消）
            async with get_session() as session:
                result = cast(
                    "CursorResult[Any]",
                    await session.execute(
                        update(AgentTicket)
                        .where(
                            AgentTicket.id == ticket_id,
                            AgentTicket.status != "ended",
                        )
                        .values(
                            assignment="running",
                            stalled=False,
                            last_step_at=datetime.now(UTC),
                            revision=AgentTicket.revision + 1,
                        )
                    ),
                )
                if not result.rowcount:
                    await session.rollback()
                    return
                await session.commit()
            self.events.publish("running", ticket_id)

            if active is not None:
                if active.cancel_requested:
                    return
                active.state = "running"
            await self._run_pi_worker(
                ticket=ticket,
                endpoint=endpoint,
                l1_index=l1_index,
                workspace_extra_instructions=extra_instructions,
                resume_instruction=resume_instruction,
                active=active,
            )

        finally:
            if active is not None and self._active.get(ticket_id) is active:
                self._active.pop(ticket_id, None)
            if acquired:
                self.pool.release(used_reserved=used_reserved)

    async def _run_pi_worker(
        self,
        *,
        ticket: AgentTicket,
        endpoint: Any,
        l1_index: str,
        workspace_extra_instructions: str,
        resume_instruction: str | None,
        active: _ActiveWorker | None,
    ) -> None:
        """在隔离 Pi Sidecar 容器内执行票据，支持取消、超时冷续与运行中 tell。"""
        ticket_id = ticket.id
        outcome = WorkerOutcome()

        fresh_parts = [f"【任务目标】\n{ticket.goal}"]
        if ticket.context_text:
            fresh_parts.append(f"【群聊上下文】\n{ticket.context_text}")
        fresh_parts.append(f"【发起人】{ticket.requester_name}({ticket.requester_id})")
        if resume_instruction:
            fresh_parts.append(f"【补充/修改要求】\n{resume_instruction}")
        fresh_prompt = "\n\n".join(fresh_parts)

        if ticket.pi_session_id:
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

        async def _on_session_started(sid: str) -> None:
            ticket.pi_session_id = sid
            async with get_session() as session:
                await session.execute(
                    update(AgentTicket)
                    .where(AgentTicket.id == ticket_id)
                    .values(pi_session_id=sid)
                )
                await session.commit()

        async def _on_step(
            updated_trace: list[dict[str, Any]], updated_cursor: int
        ) -> None:
            nonlocal trace, step_cursor
            trace = updated_trace
            step_cursor = updated_cursor
            async with get_session() as session:
                await session.execute(
                    update(AgentTicket)
                    .where(
                        AgentTicket.id == ticket_id,
                        AgentTicket.status != "ended",
                    )
                    .values(
                        worker_step_cursor=step_cursor,
                        last_step_at=datetime.now(UTC),
                        stalled=False,
                        worker_trace=trace,
                    )
                )
                await session.commit()
            self.events.publish("step", ticket_id)

        def _on_gateway_issued(token: str | None) -> None:
            if active is not None:
                active.gateway_token = token

        async def _record_cancelled_exit(session_id: str | None = None) -> None:
            values: dict[str, Any] = {
                "assignment": "ended",
                "stalled": False,
                "worker_trace": trace,
                "revision": AgentTicket.revision + 1,
            }
            if session_id:
                values["pi_session_id"] = session_id
            async with get_session() as session:
                await session.execute(
                    update(AgentTicket)
                    .where(AgentTicket.id == ticket_id)
                    .values(**values)
                )
                await session.commit()

        async def _settle_if_open(
            *,
            outcome_val: str,
            report_kind: str | None = None,
            report_summary: str | None = None,
            report_question: str | None = None,
            session_id: str | None = None,
        ) -> bool:
            """单事务原子条件结算：仅当工单仍未结束且未被取消时更新状态并写报告。"""
            if active is not None and active.cancel_requested:
                return False
            values: dict[str, Any] = {
                "assignment": "idle",
                "stalled": False,
                "worker_trace": trace,
                "outcome": outcome_val,
                "delivered": False,
                "revision": AgentTicket.revision + 1,
            }
            if session_id:
                values["pi_session_id"] = session_id
            async with get_session() as session:
                result = cast(
                    "CursorResult[Any]",
                    await session.execute(
                        update(AgentTicket)
                        .where(
                            AgentTicket.id == ticket_id,
                            AgentTicket.status != "ended",
                        )
                        .values(**values)
                    ),
                )
                if not result.rowcount:
                    await session.rollback()
                    return False
                if report_kind is not None and report_summary is not None:
                    session.add(
                        AgentTicketReport(
                            ticket_id=ticket_id,
                            kind=report_kind,
                            actor="worker",
                            summary=report_summary.strip(),
                            question=(
                                report_question.strip() if report_question else None
                            ),
                        )
                    )
                await session.commit()
            return True

        try:
            while True:
                if active is not None and active.cancel_requested:
                    active.state = "settling"
                    await _record_cancelled_exit()
                    self.events.publish("cancelled", ticket_id)
                    return

                if active is not None and active.pending_tells:
                    injected = "\n\n".join(active.pending_tells)
                    active.pending_tells.clear()
                    turn_prompt = f"{turn_prompt}\n\n{injected}"
                    fresh_prompt = f"{fresh_prompt}\n\n{injected}"
                if active is not None:
                    active.run_id = secrets.token_hex(8)
                    active.interrupt_event = asyncio.Event()

                try:
                    res = await pi_runner.run_pi_ticket(
                        ticket=ticket,
                        endpoint=endpoint,
                        prompt=turn_prompt,
                        fresh_fallback_prompt=fresh_prompt,
                        l1_rules_index=l1_index,
                        workspace_extra_instructions=workspace_extra_instructions,
                        outcome=outcome,
                        initial_trace=trace,
                        initial_step_cursor=step_cursor,
                        on_session_started=_on_session_started,
                        on_step=_on_step,
                        run_id=active.run_id if active is not None else None,
                        interrupt_event=(
                            active.interrupt_event if active is not None else None
                        ),
                        on_gateway_issued=_on_gateway_issued,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    if (
                        active is not None
                        and active.pending_tells
                        and not active.cancel_requested
                    ):
                        injected = "\n\n".join(active.pending_tells)
                        active.pending_tells.clear()
                        turn_prompt = f"{turn_prompt}\n\n{injected}"
                        fresh_prompt = f"{fresh_prompt}\n\n{injected}"
                        outcome.reported_ready = None
                        outcome.reported_blocked_summary = None
                        outcome.reported_blocked_question = None
                        continue
                    if active is not None:
                        active.state = "settling"
                        if active.cancel_requested:
                            await _record_cancelled_exit()
                            self.events.publish("cancelled", ticket_id)
                            return
                    logger.opt(exception=e).error(f"工单 #{ticket_id} Pi 容器调度异常")
                    if await _settle_if_open(
                        outcome_val="failed",
                        report_kind="failed",
                        report_summary=f"Pi 容器调度异常：{type(e).__name__}: {e}",
                    ):
                        self.events.publish("failed", ticket_id)
                        await self.try_deliver_ticket(ticket_id)
                    return

                trace = res.trace
                step_cursor = res.step_cursor
                if res.session_id:
                    ticket.pi_session_id = res.session_id
                if res.final_output:
                    final_output_text = res.final_output

                # 运行中收到 tell 注入：若未被用户显式取消，立刻用同一 session_id 续跑
                if (
                    active is not None
                    and active.pending_tells
                    and not active.cancel_requested
                ):
                    injected = "\n\n".join(active.pending_tells)
                    active.pending_tells.clear()
                    # 若本轮尚未完成任何模型回合（启动即被中断），保留原 turn_prompt
                    turn_prompt = (
                        injected if res.turns > 0 else f"{turn_prompt}\n\n{injected}"
                    )
                    fresh_prompt = f"{fresh_prompt}\n\n{injected}"
                    outcome.reported_ready = None
                    outcome.reported_blocked_summary = None
                    outcome.reported_blocked_question = None
                    continue

                # 退出执行循环前原子关闭 in-flight tell 窗口，后续 tell 自动走保留槽冷续
                if active is not None:
                    active.state = "settling"

                if res.cancelled or (active is not None and active.cancel_requested):
                    await _record_cancelled_exit(session_id=res.session_id)
                    self.events.publish("cancelled", ticket_id)
                    return

                if res.timed_out:
                    logger.warning(f"工单 #{ticket_id} Pi 容器执行超时")
                    if await _settle_if_open(
                        outcome_val="blocked",
                        report_kind="blocked",
                        report_summary=(
                            f"Pi 容器单轮超时（{runtime_config.pi_run_timeout}s），"
                            "已保留容器工作区文件与会话上下文。"
                        ),
                        report_question=(
                            "是否继续推进（回复「继续」或 retry 可续跑原会话），"
                            "还是先看当前进展？"
                        ),
                        session_id=res.session_id,
                    ):
                        self.events.publish("blocked", ticket_id)
                        await self.try_deliver_ticket(ticket_id)
                    return

                if res.error:
                    logger.error(
                        f"工单 #{ticket_id} Pi 容器 Worker 执行失败：{res.error}"
                    )
                    if await _settle_if_open(
                        outcome_val="failed",
                        report_kind="failed",
                        report_summary=f"执行出错：{res.error}",
                        session_id=res.session_id,
                    ):
                        self.events.publish("failed", ticket_id)
                        await self.try_deliver_ticket(ticket_id)
                    return

                break
        except asyncio.CancelledError:
            if active is not None:
                active.state = "settling"
                if active.gateway_token:
                    gateway.revoke_ticket_session(active.gateway_token)
            await pi_runner.cancel_pi_ticket(
                ticket_id, run_id=active.run_id if active is not None else None
            )
            raise

        # 正常退出：单事务条件结算，兜底确保一定有终端报告且不覆盖已取消工单
        fallback_kind: str | None = None
        fallback_summary: str | None = None
        if not outcome.reported_ready and not outcome.reported_blocked_question:
            fallback_kind = "ready"
            fallback_summary = final_output_text or (
                f"已生成 {len(outcome.submitted_draft_ids)} 份 Wiki 编辑草稿，"
                "等待管理员审批。"
                if outcome.submitted_draft_ids
                else "任务已完成。"
            )
        final_outcome = (
            "waiting_approval"
            if outcome.submitted_draft_ids and not outcome.reported_blocked_question
            else ("blocked" if outcome.reported_blocked_question else "ready")
        )
        if await _settle_if_open(
            outcome_val=final_outcome,
            report_kind=fallback_kind,
            report_summary=fallback_summary,
            session_id=ticket.pi_session_id,
        ):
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
            latest = _latest_report_for_stage(bundle.reports, bundle.stage)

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
        latest = _latest_report_for_stage(b.reports, b.stage)
        lines.append(
            f"- 工单 #{b.ticket.id}（{b.ticket.title}）[{STAGE_LABELS[b.stage]}]："
            f"{latest.summary if latest else ''}"
        )
    return "\n".join(lines)
