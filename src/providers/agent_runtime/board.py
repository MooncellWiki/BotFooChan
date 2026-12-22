"""票据板（TicketBoard）与工作区持久化服务。"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from nonebot import logger
from nonebot_plugin_orm import get_session
from sqlalchemy import desc, func, select, update
from sqlalchemy.engine import CursorResult

from src.providers.mediawiki import (
    MediaWikiError,
    compute_unified_diff,
    get_client,
    get_site_config,
    resolve_site_key,
)

from .config import runtime_config
from .models import (
    AgentTicket,
    AgentTicketDraft,
    AgentTicketReport,
    WikiWorkspace,
)
from .stage import TicketStage, derive_stage


class TicketClosedError(ValueError):
    """票据已结束或当前网关会话已失效，拒绝继续写入草稿或报告。"""


def _ensure_active(
    assert_active: Callable[[], bool] | None,
    ticket_id: int,
    action: str,
) -> None:
    if assert_active is not None and not assert_active():
        raise TicketClosedError(f"票据 #{ticket_id} 会话已失效，拒绝{action}")


@dataclass
class TicketBundle:
    ticket: AgentTicket
    reports: list[AgentTicketReport]
    drafts: list[AgentTicketDraft]
    stage: TicketStage


async def get_workspace(scope_id: str) -> WikiWorkspace | None:
    async with get_session() as session:
        return await session.get(WikiWorkspace, scope_id)


async def list_workspaces() -> list[WikiWorkspace]:
    async with get_session() as session:
        rows = (
            await session.scalars(
                select(WikiWorkspace).order_by(WikiWorkspace.updated_at.desc())
            )
        ).all()
        return list(rows)


async def upsert_workspace(
    scope_id: str,
    *,
    label: str = "",
    platform: str = "qq",
    default_site: str | None = None,
    wiki_enabled: bool = True,
    allow_sandbox: bool = True,
    allow_direct_write: bool = True,
    allow_proactive_notify: bool = False,
    extra_instructions: str = "",
) -> WikiWorkspace:
    async with get_session() as session:
        row = await session.get(WikiWorkspace, scope_id)
        if row is None:
            row = WikiWorkspace(
                scope_id=scope_id,
                label=label,
                platform=platform,
                default_site=default_site,
                wiki_enabled=wiki_enabled,
                allow_sandbox=allow_sandbox,
                allow_direct_write=allow_direct_write,
                allow_proactive_notify=allow_proactive_notify,
                extra_instructions=extra_instructions,
            )
            session.add(row)
        else:
            row.label = label
            row.platform = platform
            row.default_site = default_site
            row.wiki_enabled = wiki_enabled
            row.allow_sandbox = allow_sandbox
            row.allow_direct_write = allow_direct_write
            row.allow_proactive_notify = allow_proactive_notify
            row.extra_instructions = extra_instructions
        await session.commit()
        await session.refresh(row)
        return row


async def delete_workspace(scope_id: str) -> bool:
    async with get_session() as session:
        row = await session.get(WikiWorkspace, scope_id)
        if row is None:
            return False
        await session.delete(row)
        await session.commit()
        return True


async def create_ticket(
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
    resolved_site = resolve_site_key(site) if site else None
    async with get_session() as session:
        ticket = AgentTicket(
            scope_id=scope_id,
            adapter=adapter,
            bot_id=bot_id,
            target_json=target_json,
            requester_id=requester_id,
            requester_name=requester_name,
            title=title.strip()[:120] or goal.strip()[:48],
            goal=goal.strip(),
            context_text=context_text.strip(),
            site=resolved_site,
            priority=priority if priority in {"urgent", "normal", "low"} else "normal",
            status="open",
            assignment="queued",
            trigger_msg_id=trigger_msg_id,
        )
        session.add(ticket)
        await session.flush()
        session.add(
            AgentTicketReport(
                ticket_id=ticket.id,
                kind="progress",
                actor="super",
                summary=(
                    f"已由 {requester_name or requester_id} 发起建单：{ticket.title}"
                ),
            )
        )
        await session.commit()
        await session.refresh(ticket)
        return ticket


async def get_ticket_bundle(ticket_id: int) -> TicketBundle | None:
    async with get_session() as session:
        ticket = await session.get(AgentTicket, ticket_id)
        if ticket is None:
            return None
        reports = list(
            (
                await session.scalars(
                    select(AgentTicketReport)
                    .where(AgentTicketReport.ticket_id == ticket_id)
                    .order_by(AgentTicketReport.id.asc())
                )
            ).all()
        )
        drafts = list(
            (
                await session.scalars(
                    select(AgentTicketDraft)
                    .where(AgentTicketDraft.ticket_id == ticket_id)
                    .order_by(AgentTicketDraft.id.asc())
                )
            ).all()
        )
    latest = reports[-1] if reports else None
    return TicketBundle(
        ticket=ticket,
        reports=reports,
        drafts=drafts,
        stage=derive_stage(ticket, latest, drafts),
    )


async def find_ticket_by_ref(scope_id: str, ref_id: str) -> TicketBundle | None:
    """按交付卡片的 ``ref_idx`` / ``message_id`` 反查对应票据（用于引用审批）。"""
    if not ref_id:
        return None
    async with get_session() as session:
        ticket_id = await session.scalar(
            select(AgentTicket.id)
            .where(
                AgentTicket.scope_id == scope_id,
                AgentTicket.delivery_ref_id == str(ref_id),
            )
            .order_by(AgentTicket.id.desc())
            .limit(1)
        )
    if ticket_id is None:
        return None
    return await get_ticket_bundle(ticket_id)


async def list_tickets(
    *,
    scope_id: str | None = None,
    status: str | None = None,
    site: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[TicketBundle], int]:
    conditions: list[Any] = []
    if scope_id is not None:
        conditions.append(AgentTicket.scope_id == scope_id)
    if status is not None:
        conditions.append(AgentTicket.status == status)
    if site is not None:
        conditions.append(AgentTicket.site == site)

    async with get_session() as session:
        total = (
            await session.scalar(
                select(func.count()).select_from(AgentTicket).where(*conditions)
            )
            or 0
        )
        tickets = list(
            (
                await session.scalars(
                    select(AgentTicket)
                    .where(*conditions)
                    .order_by(desc(AgentTicket.id))
                    .limit(limit)
                    .offset(offset)
                )
            ).all()
        )
        if not tickets:
            return [], total
        ids = [t.id for t in tickets]
        reports = list(
            (
                await session.scalars(
                    select(AgentTicketReport)
                    .where(AgentTicketReport.ticket_id.in_(ids))
                    .order_by(AgentTicketReport.id.asc())
                )
            ).all()
        )
        drafts = list(
            (
                await session.scalars(
                    select(AgentTicketDraft)
                    .where(AgentTicketDraft.ticket_id.in_(ids))
                    .order_by(AgentTicketDraft.id.asc())
                )
            ).all()
        )

    reports_by_ticket: dict[int, list[AgentTicketReport]] = {i: [] for i in ids}
    for r in reports:
        reports_by_ticket[r.ticket_id].append(r)
    drafts_by_ticket: dict[int, list[AgentTicketDraft]] = {i: [] for i in ids}
    for d in drafts:
        drafts_by_ticket[d.ticket_id].append(d)

    bundles = [
        TicketBundle(
            ticket=t,
            reports=reports_by_ticket[t.id],
            drafts=drafts_by_ticket[t.id],
            stage=derive_stage(
                t,
                reports_by_ticket[t.id][-1] if reports_by_ticket[t.id] else None,
                drafts_by_ticket[t.id],
            ),
        )
        for t in tickets
    ]
    return bundles, total


async def add_report(
    ticket_id: int,
    *,
    kind: str,
    summary: str,
    actor: str = "worker",
    question: str | None = None,
    outcome: str | None = None,
    mark_undelivered: bool = False,
    require_open: bool = False,
    assert_active: Callable[[], bool] | None = None,
) -> AgentTicketReport:
    _ensure_active(assert_active, ticket_id, "写入报告")
    async with get_session() as session:
        values: dict[str, Any] = {"revision": AgentTicket.revision + 1}
        if outcome is not None:
            values["outcome"] = outcome
        if mark_undelivered:
            values["delivered"] = False
        stmt = update(AgentTicket).where(AgentTicket.id == ticket_id)
        if require_open:
            stmt = stmt.where(AgentTicket.status != "ended")
        result = cast("CursorResult[Any]", await session.execute(stmt.values(**values)))
        if not result.rowcount:
            await session.rollback()
            if require_open:
                ticket = await session.get(AgentTicket, ticket_id)
                if ticket is not None:
                    raise TicketClosedError(f"票据 #{ticket_id} 已结束，拒绝写入报告")
            raise LookupError(f"票据 #{ticket_id} 不存在")
        if assert_active is not None and not assert_active():
            await session.rollback()
            raise TicketClosedError(f"票据 #{ticket_id} 会话已失效，拒绝写入报告")
        report = AgentTicketReport(
            ticket_id=ticket_id,
            kind=kind,
            actor=actor,
            summary=summary.strip(),
            question=question.strip() if question else None,
        )
        session.add(report)
        await session.commit()
        await session.refresh(report)
        return report


async def create_draft(
    ticket_id: int,
    *,
    site: str,
    page_title: str,
    proposed_text: str,
    edit_summary: str,
    save_to_sandbox: bool | None = None,
    expected_base_rev_id: int | None = None,
    expect_added: int | None = None,
    expect_removed: int | None = None,
    max_removed: int | None = None,
    require_open: bool = False,
    assert_active: Callable[[], bool] | None = None,
) -> AgentTicketDraft:
    """为票据生成带基线版本号、Unified Diff 与 action=parse 校验的草稿。"""
    _ensure_active(assert_active, ticket_id, "提交草稿")
    site_key = resolve_site_key(site)
    client = get_client(site_key)
    page = await client.get_page(page_title)
    if expected_base_rev_id is not None and page.rev_id != expected_base_rev_id:
        raise ValueError(
            f"页面基线已变化：期望 rev_id={expected_base_rev_id}，"
            f"线上当前为 {page.rev_id}，请重新拉取源码后再改。"
        )
    diff_text, added, removed = compute_unified_diff(
        page.content, proposed_text, page.title
    )
    if expect_added is not None and added != expect_added:
        raise ValueError(
            f"新增行数不符预期：期望 +{expect_added}，"
            f"实际 +{added}/-{removed}，已拒绝建稿。"
        )
    if expect_removed is not None and removed != expect_removed:
        raise ValueError(
            f"删除行数不符预期：期望 -{expect_removed}，"
            f"实际 +{added}/-{removed}，已拒绝建稿。"
        )
    if max_removed is not None and removed > max_removed:
        raise ValueError(
            f"删除行数超过上限（max_removed={max_removed}）："
            f"实际 +{added}/-{removed}，已拒绝建稿。"
        )
    _ensure_active(assert_active, ticket_id, "提交草稿")
    parse = await client.parse_wikitext(page.title, proposed_text)
    _ensure_active(assert_active, ticket_id, "提交草稿")

    sandbox_title: str | None = None
    sandbox_url: str | None = None

    async with get_session() as session:
        ticket = await session.get(AgentTicket, ticket_id)
        if ticket is None:
            raise LookupError(f"票据 #{ticket_id} 不存在")
        if require_open and ticket.status == "ended":
            raise TicketClosedError(f"票据 #{ticket_id} 已结束，拒绝提交草稿")
        workspace = await session.get(WikiWorkspace, ticket.scope_id)
        allow_sandbox = workspace.allow_sandbox if workspace is not None else True
        want_sandbox = (
            runtime_config.auto_sandbox_draft
            if save_to_sandbox is None
            else save_to_sandbox
        )

    _ensure_active(assert_active, ticket_id, "提交草稿")
    site_cfg = get_site_config(site_key)
    if (
        want_sandbox
        and allow_sandbox
        and site_cfg.has_credentials
        and site_cfg.sandbox_prefix
    ):
        try:
            sb = await client.save_sandbox(
                f"ticket-{ticket_id}-{page.title}",
                proposed_text,
                f"BotFooChan #{ticket_id} 草稿预览：{edit_summary}",
            )
            sandbox_title = sb.title
            sandbox_url = sb.url
        except MediaWikiError as e:
            logger.warning(f"票据 #{ticket_id} 写入沙盒失败（已跳过）：{e}")

    _ensure_active(assert_active, ticket_id, "提交草稿")
    async with get_session() as session:
        stmt = (
            update(AgentTicket)
            .where(AgentTicket.id == ticket_id)
            .values(
                site=func.coalesce(func.nullif(AgentTicket.site, ""), site_key),
                outcome="waiting_approval",
                delivered=False,
                revision=AgentTicket.revision + 1,
            )
        )
        if require_open:
            stmt = stmt.where(AgentTicket.status != "ended")
        result = cast("CursorResult[Any]", await session.execute(stmt))
        if not result.rowcount:
            await session.rollback()
            if require_open:
                ticket = await session.get(AgentTicket, ticket_id)
                if ticket is not None:
                    raise TicketClosedError(f"票据 #{ticket_id} 已结束，拒绝提交草稿")
            raise LookupError(f"票据 #{ticket_id} 不存在")
        if assert_active is not None and not assert_active():
            await session.rollback()
            raise TicketClosedError(f"票据 #{ticket_id} 会话已失效，拒绝提交草稿")
        # 同票据同页面的旧待审草稿自动标 superseded，避免并列多份过时草稿
        old_drafts = (
            await session.scalars(
                select(AgentTicketDraft).where(
                    AgentTicketDraft.ticket_id == ticket_id,
                    AgentTicketDraft.site == site_key,
                    AgentTicketDraft.page_title == page.title,
                    AgentTicketDraft.status.in_(["pending", "conflict"]),
                )
            )
        ).all()
        for old in old_drafts:
            old.status = "superseded"

        draft = AgentTicketDraft(
            ticket_id=ticket_id,
            site=site_key,
            page_title=page.title,
            namespace=page.namespace,
            base_rev_id=page.rev_id,
            base_timestamp=page.timestamp,
            original_text=page.content,
            proposed_text=proposed_text,
            unified_diff=diff_text,
            added_lines=added,
            removed_lines=removed,
            edit_summary=edit_summary.strip()[:450],
            parse_ok=parse.ok,
            parse_warnings=parse.warnings,
            lua_errors=parse.lua_errors,
            sandbox_title=sandbox_title,
            sandbox_url=sandbox_url,
            status="pending",
        )
        session.add(draft)
        await session.flush()

        status_note = (
            "parse 校验通过"
            if parse.ok
            else f"parse 发现 {len(parse.lua_errors)} 处报错"
        )
        session.add(
            AgentTicketReport(
                ticket_id=ticket_id,
                kind="draft",
                actor="worker",
                summary=(
                    f"已生成草稿 #{draft.id}：[{site_key}] {page.title} "
                    f"(+{added}/-{removed}，{status_note})"
                ),
            )
        )
        if assert_active is not None and not assert_active():
            await session.rollback()
            raise TicketClosedError(f"票据 #{ticket_id} 会话已失效，拒绝提交草稿")
        await session.commit()
        await session.refresh(draft)
        return draft


async def withdraw_draft(
    ticket_id: int,
    draft_id: int,
    *,
    reason: str = "",
    actor: str = "worker",
    require_open: bool = False,
    assert_active: Callable[[], bool] | None = None,
) -> AgentTicketDraft:
    """由 Worker 主动撤回本票据上尚未提交的错误草稿（避免脏草稿留在待审区）。"""
    _ensure_active(assert_active, ticket_id, "撤回草稿")
    async with get_session() as session:
        if require_open:
            result = cast(
                "CursorResult[Any]",
                await session.execute(
                    update(AgentTicket)
                    .where(
                        AgentTicket.id == ticket_id,
                        AgentTicket.status != "ended",
                    )
                    .values(revision=AgentTicket.revision + 1)
                ),
            )
            if not result.rowcount:
                await session.rollback()
                ticket = await session.get(AgentTicket, ticket_id)
                if ticket is not None:
                    raise TicketClosedError(f"票据 #{ticket_id} 已结束，拒绝撤回草稿")
                raise LookupError(f"票据 #{ticket_id} 不存在")

        draft = await session.get(AgentTicketDraft, draft_id)
        if draft is None or draft.ticket_id != ticket_id:
            await session.rollback()
            raise LookupError(f"票据 #{ticket_id} 下不存在草稿 #{draft_id}")
        current_status = draft.status
        if current_status not in {"pending", "conflict"}:
            await session.rollback()
            raise ValueError(f"草稿 #{draft_id} 当前状态为 {current_status}，无法撤回")
        draft.status = "withdrawn"

        session.add(
            AgentTicketReport(
                ticket_id=ticket_id,
                kind="note",
                actor=actor,
                summary=(
                    f"已撤回草稿 #{draft.id}（[{draft.site}] {draft.page_title}）"
                    + (f"：{reason}" if reason.strip() else "")
                ),
            )
        )
        remaining = (
            await session.scalars(
                select(AgentTicketDraft).where(
                    AgentTicketDraft.ticket_id == ticket_id,
                    AgentTicketDraft.id != draft.id,
                    AgentTicketDraft.status.in_(["pending", "conflict"]),
                )
            )
        ).all()
        if not remaining:
            outcome_stmt = update(AgentTicket).where(
                AgentTicket.id == ticket_id,
                AgentTicket.outcome == "waiting_approval",
            )
            if require_open:
                outcome_stmt = outcome_stmt.where(AgentTicket.status != "ended")
            await session.execute(outcome_stmt.values(outcome=None))
        if not require_open:
            await session.execute(
                update(AgentTicket)
                .where(AgentTicket.id == ticket_id)
                .values(revision=AgentTicket.revision + 1)
            )
        if assert_active is not None and not assert_active():
            await session.rollback()
            raise TicketClosedError(f"票据 #{ticket_id} 会话已失效，拒绝撤回草稿")
        await session.commit()
        await session.refresh(draft)
        return draft


async def mark_delivered(
    ticket_id: int,
    *,
    ref_id: str = "",
    end_if_readonly: bool = False,
) -> None:
    async with get_session() as session:
        ticket = await session.get(AgentTicket, ticket_id)
        if ticket is None:
            return
        ticket.delivered = True
        if ref_id:
            ticket.delivery_ref_id = ref_id
        if end_if_readonly and ticket.outcome == "ready":
            ticket.status = "ended"
            ticket.assignment = "ended"
            ticket.ended_reason = "delivered"
            ticket.ended_at = datetime.now(UTC)
        ticket.revision += 1
        await session.commit()


async def summarize_open_tickets(scope_id: str) -> str:
    """给 Super 每轮动态注入的本群活跃票据摘要（类似 Super-110 context）。"""
    bundles, _ = await list_tickets(scope_id=scope_id, status="open", limit=15)
    if not bundles:
        return "（当前会话没有进行中的后台工单）"
    lines: list[str] = []
    for b in bundles:
        t = b.ticket
        latest = b.reports[-1] if b.reports else None
        extra = ""
        if b.stage == "waiting_approval":
            pending = [d for d in b.drafts if d.status in {"pending", "conflict"}]
            pages = "、".join(
                f"草稿#{d.id}[{d.site}:{d.page_title} "
                f"+{d.added_lines}/-{d.removed_lines}]"
                for d in pending
            )
            extra = f" | 待审：{pages}"
        elif b.stage == "waiting_answer" and latest and latest.question:
            extra = f" | 等人回答：{latest.question[:120]}"
        elif latest:
            extra = f" | 最新：{latest.summary[:100]}"
        delivery_hint = "" if t.delivered else " [未送达群]"
        lines.append(
            f"- #{t.id} [{b.stage}]{delivery_hint} {t.title}"
            f"（站点:{t.site or '未定'}）{extra}"
        )
    return "\n".join(lines)
