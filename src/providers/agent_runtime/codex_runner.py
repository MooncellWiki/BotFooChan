"""容器化 Wiki Worker 执行后端（驱动 Sidecar 容器内的 Pi Coding Agent）。

将全部只读查询、解包脚本与局部 Patch 能力放入隔离容器工作区：
- 工作区内预装 ``fgo-wikibot``（MooncellWiki/fgo-wikibot）、可选只读挂载的
  ``seraph``（MooncellWiki/seraph）以及受控内网网关 CLI（``wiki-mw`` /
  ``wiki-draft`` / ``wiki-report`` / ``wiki-torappu`` / ``wiki-web``）；
- 走标准 OpenAI Responses / OpenAI Chat / Anthropic Messages API，不受 Codex
  BYOK 限制，支持 BotFooChan 注册表中的任意服务商与自定义模型；
- 凭据隔离：MediaWiki BotPassword 永远留在 BotFooChan 侧；
- 流式可观测：消费 ``pi --mode json`` 的 NDJSON 事件，实时写入 ``worker_trace``、
  ``worker_step_cursor``、``codex_thread_id``（Pi session ID）与
  ``llm_invocation`` 用量记录；
- 冷续与取消：利用 Pi ``--session`` 复用已下载的页面与解包缓存，取消时直接终止
  容器内进程组。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
from pathlib import Path
import time
from typing import Any

import httpx
from nonebot import logger
from nonebot_plugin_orm import get_session

from src.providers.llm import ModelEndpoint
from src.providers.llm.records import LLMInvocation, records_config

from . import gateway
from .config import (
    resolved_codex_gateway_url,
    resolved_codex_runner_token,
    resolved_codex_runner_url,
    runtime_config,
)
from .models import AgentTicket
from .worker import WorkerOutcome

StepCallback = Callable[[list[dict[str, Any]], int], Awaitable[None]]


@dataclass
class CodexRunResult:
    thread_id: str | None = None
    final_output: str = ""
    cancelled: bool = False
    timed_out: bool = False
    error: str | None = None
    returncode: int | None = None
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    turns: int = 0
    tool_calls: int = 0
    trace: list[dict[str, Any]] = field(default_factory=list)
    step_cursor: int = 0


_AGENTS_TEMPLATE = Path(__file__).with_name("codex_agents_template.md")


def build_agents_md(
    *,
    ticket_id: int,
    default_site: str | None,
    l1_rules_index: str,
    workspace_extra_instructions: str = "",
) -> str:
    """为单张工单生成工作区根目录的 ``AGENTS.md`` 行动手册与工具说明。"""
    site_hint = (
        f"本票据默认站点：`{default_site}`"
        "（各 CLI 均可通过 `--site mooncell|prts` 显式指定）。"
        if default_site
        else "本票据未预设站点，请在命令中显式传 `--site mooncell` 或 `--site prts`。"
    )
    base = (
        _AGENTS_TEMPLATE.read_text(encoding="utf-8")
        .replace("{ticket_id}", str(ticket_id))
        .replace("{site_hint}", site_hint)
        .rstrip()
    )
    sections = [
        base,
        (
            "## 三、站点编辑规范索引"
            "（L1，命中请用 `wiki-mw rules read <slug>` 读正文）\n\n"
            f"{l1_rules_index}"
        ),
    ]
    if runtime_config.worker_extra_prompt.strip():
        sections.append(
            f"## 四、全局补充规则\n\n{runtime_config.worker_extra_prompt.strip()}"
        )
    if workspace_extra_instructions.strip():
        sections.append(
            f"## 五、本群工作区补充规则\n\n{workspace_extra_instructions.strip()}"
        )
    return "\n\n".join(sections) + "\n"


def _runner_headers() -> dict[str, str]:
    token = resolved_codex_runner_token()
    if not token:
        return {}
    return {"Authorization": f"Bearer {token}"}


def _format_pi_tool_args(tool_name: str, args: Any) -> str:
    if isinstance(args, dict):
        if tool_name == "bash" and args.get("command"):
            return str(args["command"]).strip()[:240]
        if tool_name in {"read", "edit", "write"} and args.get("path"):
            return str(args["path"]).strip()[:240]
        if tool_name in {"grep", "find", "ls"}:
            parts = [
                f"{k}={v}"
                for k in ("pattern", "path")
                if (v := args.get(k)) is not None
            ]
            if parts:
                return " ".join(parts)[:240]
        return json.dumps(args, ensure_ascii=False)[:240]
    return str(args or "")[:240]


def _extract_codex_trace(event: dict[str, Any]) -> list[dict[str, Any]]:
    """从 Pi（及兼容 Codex）JSONL 事件提取精简步骤轨迹，供 peek 与 WebUI 展示。"""
    etype = event.get("type")
    now = datetime.now(UTC).isoformat()

    # ---------- Pi JSONL 事件 ----------
    if etype == "tool_execution_start":
        tool_name = str(event.get("toolName") or "tool").strip()
        preview = _format_pi_tool_args(tool_name, event.get("args"))
        return [{"at": now, "tool": tool_name, "args": preview}]
    if etype == "tool_execution_end" and event.get("isError"):
        tool_name = str(event.get("toolName") or "tool").strip()
        return [{"at": now, "tool": f"{tool_name}(error)", "args": ""}]
    if etype == "compaction_start":
        reason = str(event.get("reason") or "auto")
        return [{"at": now, "tool": "compaction", "args": reason}]

    # ---------- 兼容旧 Codex JSONL 事件 ----------
    if etype not in {"item.started", "item.completed"}:
        return []
    item = event.get("item")
    if not isinstance(item, dict):
        return []
    itype = str(item.get("type", ""))

    if itype == "command_execution" and etype == "item.started":
        cmd = str(item.get("command", "")).strip()
        if cmd:
            return [{"at": now, "tool": "bash", "args": cmd[:240]}]
    elif itype == "command_execution" and etype == "item.completed":
        exit_code = item.get("exit_code")
        if exit_code not in (None, 0):
            cmd = str(item.get("command", "")).strip()
            return [
                {
                    "at": now,
                    "tool": f"bash(exit={exit_code})",
                    "args": cmd[:220],
                }
            ]
    elif itype == "file_change" and etype == "item.completed":
        changes = item.get("changes") or []
        paths = [
            str(c.get("path", ""))
            for c in changes
            if isinstance(c, dict) and c.get("path")
        ]
        summary = ", ".join(paths[:6]) or "file_change"
        return [{"at": now, "tool": "file_change", "args": summary[:240]}]
    elif itype == "web_search" and etype == "item.completed":
        query = str(item.get("query", "")).strip()
        return [{"at": now, "tool": "web_search", "args": query[:240]}]
    return []


def _extract_pi_assistant_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if not isinstance(content, list):
        return ""
    chunks = [
        str(part.get("text", "")).strip()
        for part in content
        if isinstance(part, dict)
        and part.get("type") == "text"
        and str(part.get("text", "")).strip()
    ]
    return "\n\n".join(chunks).strip()


async def _record_codex_invocation(
    *,
    ticket: AgentTicket,
    endpoint: ModelEndpoint,
    result: CodexRunResult,
    started_monotonic: float,
) -> None:
    if not records_config.enabled:
        return
    status = "cancelled" if result.cancelled else ("error" if result.error else "ok")
    row = LLMInvocation(
        created_at=datetime.now(UTC),
        task=f"wiki_worker#{ticket.id}",
        adapter=ticket.adapter,
        bot_id=ticket.bot_id,
        session_id=ticket.scope_id,
        user_id=ticket.requester_id,
        model_alias=endpoint.alias,
        provider=endpoint.provider,
        model_name=endpoint.name,
        api_type=f"pi:{endpoint.resolved_api_type}"[:16],
        status=status,
        error=result.error[:4000] if result.error else None,
        latency_ms=int((time.perf_counter() - started_monotonic) * 1000),
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        cache_read_tokens=result.cached_input_tokens,
        requests=result.turns,
        tool_calls=result.tool_calls,
        web_search=runtime_config.worker_web_search,
        output_preview=result.final_output[:500],
        messages=None,
    )
    try:
        async with get_session() as session:
            session.add(row)
            await session.commit()
    except Exception as e:
        logger.opt(exception=e).warning("记录容器 Worker 调用用量失败")


def _looks_like_missing_thread(error_text: str) -> bool:
    lower = error_text.lower()
    return any(
        needle in lower
        for needle in (
            "session not found",
            "thread not found",
            "no rollout found",
            "could not find session",
            "unknown session",
            "not found in sessions",
        )
    )


async def run_codex_ticket(
    *,
    ticket: AgentTicket,
    endpoint: ModelEndpoint,
    prompt: str,
    fresh_fallback_prompt: str,
    l1_rules_index: str,
    workspace_extra_instructions: str,
    outcome: WorkerOutcome,
    initial_trace: list[dict[str, Any]],
    initial_step_cursor: int,
    on_thread_started: Callable[[str], Awaitable[None]],
    on_step: StepCallback,
) -> CodexRunResult:
    """将单张票据发往 Pi Sidecar 容器执行并实时消费 NDJSON 事件流。"""
    runner_url = resolved_codex_runner_url()
    if not runner_url:
        raise RuntimeError(
            "已启用容器 Worker 后端，但未配置 CODEX_RUNNER_URL（如 http://codex:8099）"
        )
    if not endpoint.api_key:
        raise RuntimeError(f"模型 {endpoint.name} 对应的服务商未配置 API Key")

    agents_md = build_agents_md(
        ticket_id=ticket.id,
        default_site=ticket.site,
        l1_rules_index=l1_rules_index,
        workspace_extra_instructions=workspace_extra_instructions,
    )
    gateway_session = gateway.issue_ticket_session(
        ticket.id, default_site=ticket.site, outcome=outcome
    )
    started_monotonic = time.perf_counter()
    result = CodexRunResult(
        thread_id=ticket.codex_thread_id,
        trace=list(initial_trace),
        step_cursor=initial_step_cursor,
    )

    try:
        attempts: list[tuple[str | None, str]] = [(ticket.codex_thread_id, prompt)]
        for attempt_idx in range(2):
            thread_id, current_prompt = attempts[attempt_idx]
            payload = {
                "ticket_id": ticket.id,
                "thread_id": thread_id,
                "prompt": current_prompt,
                "agents_md": agents_md,
                "model": endpoint.name,
                "base_url": endpoint.resolved_base_url,
                "api_key": endpoint.api_key,
                "api_type": endpoint.resolved_api_type,
                "vision": endpoint.supports_vision,
                "proxy": endpoint.proxy,
                "web_search": runtime_config.worker_web_search,
                "reasoning_effort": runtime_config.codex_reasoning_effort,
                "gateway_url": resolved_codex_gateway_url(),
                "gateway_token": gateway_session.token,
                "default_site": ticket.site,
                "timeout_sec": runtime_config.codex_run_timeout,
            }

            turn_error: str | None = None
            stderr_tail = ""
            attempt_turns = 0

            async with (
                httpx.AsyncClient(
                    timeout=httpx.Timeout(
                        connect=15.0,
                        read=None,
                        write=30.0,
                        pool=15.0,
                    ),
                    trust_env=False,
                ) as client,
                client.stream(
                    "POST",
                    f"{runner_url}/runs",
                    headers=_runner_headers(),
                    json=payload,
                ) as resp,
            ):
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", errors="replace")
                    raise RuntimeError(
                        f"Wiki Sidecar 返回 HTTP {resp.status_code}: {body[:500]}"
                    )

                async for raw_line in resp.aiter_lines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        logger.debug(
                            f"工单 #{ticket.id} 忽略非 JSON 输出：{line[:200]}"
                        )
                        continue
                    if not isinstance(event, dict):
                        continue

                    etype = event.get("type")
                    if etype == "session":
                        sid = str(event.get("id", "")).strip()
                        if sid and sid != result.thread_id:
                            result.thread_id = sid
                            await on_thread_started(sid)
                    elif etype == "thread.started":
                        tid = str(event.get("thread_id", "")).strip()
                        if tid:
                            result.thread_id = tid
                            await on_thread_started(tid)
                    elif etype in {
                        "tool_execution_start",
                        "tool_execution_end",
                        "compaction_start",
                        "item.started",
                        "item.completed",
                    }:
                        entries = _extract_codex_trace(event)
                        item = event.get("item")
                        if (
                            etype == "item.completed"
                            and isinstance(item, dict)
                            and item.get("type") == "agent_message"
                        ):
                            text = str(item.get("text", "")).strip()
                            if text:
                                result.final_output = text
                        if entries:
                            result.step_cursor += len(entries)
                            if etype == "tool_execution_start" or any(
                                e["tool"] in {"bash", "file_change", "web_search"}
                                for e in entries
                            ):
                                result.tool_calls += len(entries)
                            result.trace = (result.trace + entries)[-40:]
                            await on_step(result.trace, result.step_cursor)
                    elif etype == "turn_end":
                        msg = event.get("message")
                        if isinstance(msg, dict) and msg.get("role") == "assistant":
                            attempt_turns += 1
                            result.turns += 1
                            usage = msg.get("usage")
                            if isinstance(usage, dict):
                                uncached = int(usage.get("input") or 0)
                                cached = int(usage.get("cacheRead") or 0)
                                result.input_tokens += uncached + cached
                                result.cached_input_tokens += cached
                                result.output_tokens += int(usage.get("output") or 0)
                            text = _extract_pi_assistant_text(msg)
                            if text:
                                result.final_output = text
                            stop_reason = str(msg.get("stopReason") or "")
                            if stop_reason == "error":
                                turn_error = str(
                                    msg.get("errorMessage") or "模型请求失败"
                                )
                            elif stop_reason and stop_reason != "aborted":
                                turn_error = None
                    elif etype == "auto_retry_end" and not event.get("success"):
                        turn_error = str(event.get("finalError") or "自动重试后仍失败")
                    elif etype == "turn.completed":
                        attempt_turns += 1
                        result.turns += 1
                        usage = event.get("usage")
                        if isinstance(usage, dict):
                            result.input_tokens += int(usage.get("input_tokens") or 0)
                            result.cached_input_tokens += int(
                                usage.get("cached_input_tokens") or 0
                            )
                            result.output_tokens += int(usage.get("output_tokens") or 0)
                    elif etype == "turn.failed":
                        err = event.get("error")
                        if isinstance(err, dict):
                            turn_error = str(err.get("message") or err)
                        else:
                            turn_error = str(err or "turn failed")
                    elif etype == "error":
                        msg = str(event.get("message") or "")
                        if msg and not msg.startswith("Reconnecting"):
                            turn_error = msg
                    elif etype == "runner.timeout":
                        result.timed_out = True
                        turn_error = f"容器执行超时（>{event.get('timeout_sec')}s）"
                    elif etype == "runner.exit":
                        result.returncode = int(event.get("returncode") or 0)
                        result.cancelled = bool(event.get("cancelled", False))
                        if event.get("timed_out"):
                            result.timed_out = True
                        stderr_tail = str(event.get("stderr_tail") or "")

            # 若旧会话文件不存在，自动退回全新会话重跑一次
            if (
                attempt_idx == 0
                and thread_id
                and not result.cancelled
                and attempt_turns == 0
                and (result.returncode not in (None, 0))
                and _looks_like_missing_thread(f"{turn_error or ''}\n{stderr_tail}")
            ):
                logger.warning(
                    f"工单 #{ticket.id} 旧容器会话 {thread_id} 不存在，退回全新会话重跑"
                )
                result.thread_id = None
                attempts.append((None, fresh_fallback_prompt))
                continue

            if not result.cancelled:
                if turn_error:
                    result.error = turn_error
                elif result.returncode not in (None, 0):
                    detail = stderr_tail.strip() or f"退出码 {result.returncode}"
                    result.error = (
                        f"容器执行失败（exit={result.returncode}）：{detail[-800:]}"
                    )
            break

        return result
    finally:
        gateway.revoke_ticket_session(gateway_session.token)
        await _record_codex_invocation(
            ticket=ticket,
            endpoint=endpoint,
            result=result,
            started_monotonic=started_monotonic,
        )


async def cancel_codex_ticket(ticket_id: int) -> bool:
    """通知 Sidecar 终止指定工单的正在运行进程组。"""
    runner_url = resolved_codex_runner_url()
    if not runner_url:
        return False
    try:
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            resp = await client.post(
                f"{runner_url}/runs/{ticket_id}/cancel",
                headers=_runner_headers(),
            )
        return resp.is_success
    except Exception as e:
        logger.opt(exception=e).warning(f"通知 Sidecar 取消工单 #{ticket_id} 失败")
        return False


async def get_codex_health() -> dict[str, Any] | None:
    """探测 Sidecar 健康状态与工具版本。"""
    runner_url = resolved_codex_runner_url()
    if not runner_url:
        return None
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            resp = await client.get(f"{runner_url}/health")
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception as e:
        logger.debug(f"Sidecar 健康检查失败：{e}")
        return None
