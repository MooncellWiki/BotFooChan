"""确定性权限栅栏与 MediaWiki 审批提交执行层（Fail-Closed）。

铁律：
- Worker 与 Super 永远不能绕过本模块直接对主空间调用 ``action=edit``；
- 审批权在 Python 代码层强校验（绝不依赖 LLM 口头判断）：
  1. Bot 超管（``SUPERUSERS``）或已登录 WebUI 管理员拥有全局最高审批权；
  2. 群内编辑管理员按 ``WikiApprover(status="active")`` 校验作用域、站点与命名空间；
- 提交时使用落盘草稿（或 WebUI 人工微调后的正文）与原 ``base_rev_id`` 乐观锁，
  不再让模型二次生成正文。
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from nonebot import get_driver, logger
from nonebot_plugin_orm import get_session
from sqlalchemy import select

from src.providers.mediawiki import (
    EditConflictError,
    EditResult,
    MediaWikiError,
    NamespaceDeniedError,
    compute_unified_diff,
    get_client,
    get_site_config,
)

from .models import (
    AgentTicket,
    AgentTicketDraft,
    AgentTicketReport,
    WikiApprover,
    WikiWorkspace,
)


class PermissionDeniedError(PermissionError):
    """当前用户无权批准或执行该 Wiki 写操作。"""


def is_superuser(user_id: str) -> bool:
    """判断用户 ID 是否属于 NoneBot 全局 SUPERUSERS。"""
    raw = str(user_id).strip()
    if not raw:
        return False
    superusers = {str(item) for item in get_driver().config.superusers}
    # 兼容带前缀（如 qq:xxxx）与裸 ID 两种写法
    bare = raw.split(":", 1)[-1]
    return raw in superusers or bare in superusers


@dataclass(frozen=True)
class ApprovalCheck:
    allowed: bool
    is_super: bool
    reason: str
    attribution: str


async def check_approval_permission(
    scope_id: str,
    user_id: str,
    *,
    site: str,
    namespace: int,
    fallback_name: str = "",
) -> ApprovalCheck:
    """确定性校验某位用户是否有权批准提交指定站点和命名空间的草稿。"""
    if is_superuser(user_id):
        label = fallback_name or f"superuser:{user_id}"
        return ApprovalCheck(True, True, "", label)

    async with get_session() as session:
        workspace = await session.get(WikiWorkspace, scope_id)
        if workspace is not None and not workspace.allow_direct_write:
            return ApprovalCheck(False, False, "本群工作区未开启直接写入主空间权限", "")

        rows = (
            await session.scalars(
                select(WikiApprover).where(
                    WikiApprover.user_id == user_id,
                    WikiApprover.status == "active",
                    WikiApprover.scope_id.in_([scope_id, "*"]),
                )
            )
        ).all()

    matched = next((row for row in rows if "*" in row.sites or site in row.sites), None)
    if matched is None:
        return ApprovalCheck(
            False,
            False,
            "你不在本群或该站点的授权审批人名单中（仅编辑群管理员或超管可批准写入）",
            "",
        )

    site_cfg = get_site_config(site)
    if namespace in site_cfg.protected_namespaces:
        return ApprovalCheck(
            False,
            False,
            f"命名空间 {namespace} 属于受保护空间（Module/MediaWiki），"
            "仅超管可批准提交",
            "",
        )
    if site_cfg.editable_namespaces and namespace not in site_cfg.editable_namespaces:
        return ApprovalCheck(
            False,
            False,
            f"命名空间 {namespace} 未开放自动提交，仅可参考 Diff 手动编辑",
            "",
        )

    attribution = (
        matched.wiki_username
        or matched.display_name
        or fallback_name
        or f"user:{user_id}"
    )
    return ApprovalCheck(True, False, "", attribution)


async def list_approvers(
    *, scope_id: str | None = None, status: str | None = None
) -> list[WikiApprover]:
    async with get_session() as session:
        stmt = select(WikiApprover).order_by(WikiApprover.id.desc())
        if scope_id is not None:
            stmt = stmt.where(WikiApprover.scope_id == scope_id)
        if status is not None:
            stmt = stmt.where(WikiApprover.status == status)
        return list((await session.scalars(stmt)).all())


async def upsert_approver(
    *,
    scope_id: str,
    user_id: str,
    display_name: str = "",
    wiki_username: str = "",
    sites: list[str] | None = None,
    status: str = "active",
    added_by: str = "",
) -> WikiApprover:
    async with get_session() as session:
        row = await session.scalar(
            select(WikiApprover).where(
                WikiApprover.scope_id == scope_id,
                WikiApprover.user_id == user_id,
            )
        )
        if row is None:
            row = WikiApprover(
                scope_id=scope_id,
                user_id=user_id,
                display_name=display_name,
                wiki_username=wiki_username,
                sites=sites or ["*"],
                status=status,
                added_by=added_by,
            )
            session.add(row)
        else:
            if display_name:
                row.display_name = display_name
            if wiki_username:
                row.wiki_username = wiki_username
            if sites is not None:
                row.sites = sites
            row.status = status
            if added_by:
                row.added_by = added_by
        await session.commit()
        await session.refresh(row)
        return row


async def remove_approver(approver_id: int) -> bool:
    async with get_session() as session:
        row = await session.get(WikiApprover, approver_id)
        if row is None:
            return False
        await session.delete(row)
        await session.commit()
        return True


async def get_or_default_workspace(scope_id: str) -> WikiWorkspace | None:
    async with get_session() as session:
        return await session.get(WikiWorkspace, scope_id)


async def commit_draft(
    draft_id: int,
    *,
    actor_id: str,
    actor_label: str,
    is_super: bool = False,
    bypass_scope_check: bool = False,
    override_text: str | None = None,
    override_summary: str | None = None,
) -> tuple[AgentTicketDraft, EditResult]:
    """确定性执行层：校验权限后把草稿以乐观锁写入 MediaWiki。"""
    async with get_session() as session:
        draft = await session.get(AgentTicketDraft, draft_id)
        if draft is None:
            raise LookupError(f"草稿 #{draft_id} 不存在")
        ticket = await session.get(AgentTicket, draft.ticket_id)
        if ticket is None:
            raise LookupError(f"票据 #{draft.ticket_id} 不存在")

        if draft.status not in {"pending", "conflict"}:
            raise ValueError(f"草稿 #{draft_id} 当前状态为 {draft.status}，无法提交")

        if bypass_scope_check:
            allow_protected = is_super
            attribution = actor_label or actor_id
        else:
            check = await check_approval_permission(
                ticket.scope_id,
                actor_id,
                site=draft.site,
                namespace=draft.namespace,
                fallback_name=actor_label,
            )
            if not check.allowed:
                raise PermissionDeniedError(check.reason)
            allow_protected = check.is_super
            attribution = check.attribution

        final_text = override_text if override_text is not None else draft.proposed_text
        if override_text is not None and override_text != draft.proposed_text:
            diff_text, added, removed = compute_unified_diff(
                draft.original_text, final_text, draft.page_title
            )
            draft.proposed_text = final_text
            draft.unified_diff = diff_text
            draft.added_lines = added
            draft.removed_lines = removed

        base_summary = (override_summary or draft.edit_summary or ticket.title).strip()
        full_summary = f"{base_summary} [BotFooChan #{ticket.id} | 批准: {attribution}]"

        client = get_client(draft.site)
        try:
            edit_result = await client.edit_page(
                draft.page_title,
                final_text,
                full_summary,
                base_rev_id=draft.base_rev_id,
                start_timestamp=draft.base_timestamp,
                create_only=draft.base_rev_id is None and not draft.original_text,
                allow_protected=allow_protected,
            )
        except EditConflictError as e:
            draft.status = "conflict"
            draft.commit_error = str(e)
            session.add(
                AgentTicketReport(
                    ticket_id=ticket.id,
                    kind="note",
                    actor=f"approver:{attribution}",
                    summary=(
                        f"提交草稿 #{draft.id}（{draft.page_title}）发生编辑冲突，"
                        "审批期间页面已被他人修改，请让下属拉取最新版重新合并。"
                    ),
                )
            )
            ticket.revision += 1
            await session.commit()
            raise
        except (MediaWikiError, NamespaceDeniedError) as e:
            draft.commit_error = str(e)
            session.add(
                AgentTicketReport(
                    ticket_id=ticket.id,
                    kind="note",
                    actor=f"approver:{attribution}",
                    summary=f"提交草稿 #{draft.id}（{draft.page_title}）失败：{e}",
                )
            )
            ticket.revision += 1
            await session.commit()
            raise

        now = datetime.now(UTC)
        draft.status = "committed"
        draft.approved_by = attribution
        draft.approved_at = now
        draft.committed_rev_id = edit_result.new_rev_id
        draft.committed_url = edit_result.url
        draft.commit_error = None
        draft.edit_summary = base_summary

        session.add(
            AgentTicketReport(
                ticket_id=ticket.id,
                kind="committed",
                actor=f"approver:{attribution}",
                summary=(
                    f"已写入 [{draft.site}] {draft.page_title}"
                    + (
                        f"（rev {edit_result.new_rev_id}）"
                        if edit_result.new_rev_id
                        else "（内容无变化）"
                    )
                    + f"：{edit_result.url}"
                ),
            )
        )

        # 若该票所有草稿都已处理完毕，自动收口票据
        remaining = (
            await session.scalars(
                select(AgentTicketDraft).where(
                    AgentTicketDraft.ticket_id == ticket.id,
                    AgentTicketDraft.id != draft.id,
                    AgentTicketDraft.status.in_(["pending", "conflict"]),
                )
            )
        ).all()
        if not remaining:
            ticket.status = "ended"
            ticket.assignment = "ended"
            ticket.outcome = "committed"
            ticket.ended_reason = f"approved by {attribution}"
            ticket.ended_at = now
            ticket.delivered = True
        ticket.revision += 1
        await session.commit()
        await session.refresh(draft)

    logger.success(
        f"票据 #{draft.ticket_id} 草稿 #{draft.id} 已由 {attribution} 写入 "
        f"[{draft.site}] {draft.page_title} -> rev {edit_result.new_rev_id}"
    )
    return draft, edit_result


async def reject_ticket_drafts(
    ticket_id: int,
    *,
    actor_id: str,
    actor_label: str,
    reason: str = "",
    bypass_scope_check: bool = False,
) -> int:
    """驳回票据下全部待审草稿并结束票据（同样需要审批权或本人发起）。"""
    async with get_session() as session:
        ticket = await session.get(AgentTicket, ticket_id)
        if ticket is None:
            raise LookupError(f"票据 #{ticket_id} 不存在")
        drafts = list(
            (
                await session.scalars(
                    select(AgentTicketDraft).where(
                        AgentTicketDraft.ticket_id == ticket_id,
                        AgentTicketDraft.status.in_(["pending", "conflict"]),
                    )
                )
            ).all()
        )
        if not bypass_scope_check and actor_id != ticket.requester_id:
            site = drafts[0].site if drafts else (ticket.site or "*")
            ns = drafts[0].namespace if drafts else 0
            check = await check_approval_permission(
                ticket.scope_id,
                actor_id,
                site=site,
                namespace=ns,
                fallback_name=actor_label,
            )
            if not check.allowed:
                raise PermissionDeniedError(check.reason)
            actor_label = check.attribution

        now = datetime.now(UTC)
        for draft in drafts:
            draft.status = "rejected"
        ticket.status = "ended"
        ticket.assignment = "ended"
        ticket.outcome = "rejected"
        ticket.ended_reason = reason or f"rejected by {actor_label or actor_id}"
        ticket.ended_at = now
        ticket.delivered = True
        ticket.revision += 1
        session.add(
            AgentTicketReport(
                ticket_id=ticket.id,
                kind="rejected",
                actor=f"approver:{actor_label or actor_id}",
                summary=f"已驳回草稿（共 {len(drafts)} 份）"
                + (f"：{reason}" if reason else ""),
            )
        )
        await session.commit()
        return len(drafts)
