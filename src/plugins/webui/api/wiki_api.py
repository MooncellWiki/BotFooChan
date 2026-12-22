"""Wiki SuperAgent 管理后台接口：工单看板、Diff 审阅、工作区/审批人与规范库。

与 ``data_api`` / ``ops_api`` 一致，业务 provider 在接口函数内部按需导入，确保
``scripts/dump_webui_openapi.py`` 仅加载 webui 插件时也能无副作用导出 OpenAPI。
"""

from collections.abc import AsyncIterator
from datetime import datetime
import json
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from src.plugins.webui.auth import CurrentAdmin
from src.providers.settings import audit

from .common import Ok, actor, aware, bad_request, conflict, not_found

router = APIRouter(prefix="/wiki", tags=["wiki"])


# ---------- 响应与请求模型 ----------


class WorkerPoolStatus(BaseModel):
    max_workers: int
    active: int
    queued: int


class WikiSiteStatus(BaseModel):
    key: str
    name: str
    api_url: str
    has_credentials: bool
    sandbox_prefix: str


class TicketDraftSummary(BaseModel):
    id: int
    site: str
    page_title: str
    namespace: int
    base_rev_id: int | None
    added_lines: int
    removed_lines: int
    edit_summary: str
    parse_ok: bool
    status: str
    sandbox_url: str | None
    committed_rev_id: int | None
    committed_url: str | None


class TicketDraftDetail(TicketDraftSummary):
    original_text: str
    proposed_text: str
    unified_diff: str
    parse_warnings: list[str]
    lua_errors: list[str]
    sandbox_title: str | None
    approved_by: str | None
    approved_at: datetime | None
    commit_error: str | None
    created_at: datetime
    updated_at: datetime


class TicketReportOut(BaseModel):
    id: int
    kind: str
    actor: str
    summary: str
    question: str | None
    created_at: datetime


class WikiTicketSummary(BaseModel):
    id: int
    revision: int
    scope_id: str
    adapter: str
    requester_id: str
    requester_name: str
    title: str
    site: str | None
    priority: str
    status: str
    assignment: str
    outcome: str | None
    stage: str
    stage_label: str
    delivered: bool
    stalled: bool
    worker_step_cursor: int
    latest_report: str
    pending_draft_count: int
    drafts: list[TicketDraftSummary]
    created_at: datetime
    updated_at: datetime


class WikiTicketDetail(WikiTicketSummary):
    goal: str
    context_text: str
    ended_reason: str | None
    ended_at: datetime | None
    last_step_at: datetime | None
    worker_trace: list[dict[str, Any]]
    reports: list[TicketReportOut]
    draft_details: list[TicketDraftDetail]


class WikiTicketList(BaseModel):
    items: list[WikiTicketSummary]
    total: int
    pool: WorkerPoolStatus
    sites: list[WikiSiteStatus]


def _draft_summary(d: Any) -> TicketDraftSummary:
    return TicketDraftSummary(
        id=d.id,
        site=d.site,
        page_title=d.page_title,
        namespace=d.namespace,
        base_rev_id=d.base_rev_id,
        added_lines=d.added_lines,
        removed_lines=d.removed_lines,
        edit_summary=d.edit_summary,
        parse_ok=d.parse_ok,
        status=d.status,
        sandbox_url=d.sandbox_url,
        committed_rev_id=d.committed_rev_id,
        committed_url=d.committed_url,
    )


def _draft_detail(d: Any) -> TicketDraftDetail:
    return TicketDraftDetail(
        **_draft_summary(d).model_dump(),
        original_text=d.original_text,
        proposed_text=d.proposed_text,
        unified_diff=d.unified_diff,
        parse_warnings=list(d.parse_warnings or []),
        lua_errors=list(d.lua_errors or []),
        sandbox_title=d.sandbox_title,
        approved_by=d.approved_by,
        approved_at=aware(d.approved_at) if d.approved_at else None,
        commit_error=d.commit_error,
        created_at=aware(d.created_at),
        updated_at=aware(d.updated_at),
    )


def _ticket_summary(b: Any) -> WikiTicketSummary:
    from src.providers.agent_runtime import stage

    t = b.ticket
    latest = b.reports[-1].summary if b.reports else ""
    pending = sum(1 for d in b.drafts if d.status in {"pending", "conflict"})
    return WikiTicketSummary(
        id=t.id,
        revision=t.revision,
        scope_id=t.scope_id,
        adapter=t.adapter,
        requester_id=t.requester_id,
        requester_name=t.requester_name,
        title=t.title,
        site=t.site,
        priority=t.priority,
        status=t.status,
        assignment=t.assignment,
        outcome=t.outcome,
        stage=b.stage,
        stage_label=stage.STAGE_LABELS[b.stage],
        delivered=t.delivered,
        stalled=t.stalled,
        worker_step_cursor=t.worker_step_cursor,
        latest_report=latest,
        pending_draft_count=pending,
        drafts=[_draft_summary(d) for d in b.drafts],
        created_at=aware(t.created_at),
        updated_at=aware(t.updated_at),
    )


def _ticket_detail(b: Any) -> WikiTicketDetail:
    t = b.ticket
    return WikiTicketDetail(
        **_ticket_summary(b).model_dump(),
        goal=t.goal,
        context_text=t.context_text,
        ended_reason=t.ended_reason,
        ended_at=aware(t.ended_at) if t.ended_at else None,
        last_step_at=aware(t.last_step_at) if t.last_step_at else None,
        worker_trace=list(t.worker_trace or []),
        reports=[
            TicketReportOut(
                id=r.id,
                kind=r.kind,
                actor=r.actor,
                summary=r.summary,
                question=r.question,
                created_at=aware(r.created_at),
            )
            for r in b.reports
        ],
        draft_details=[_draft_detail(d) for d in b.drafts],
    )


# ---------- 工单看板与 SSE ----------


@router.get("/tickets")
async def list_wiki_tickets(
    ticket_status: Annotated[
        Literal["open", "ended"] | None, Query(alias="status")
    ] = None,
    site: Annotated[str | None, Query()] = None,
    scope_id: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> WikiTicketList:
    """Wiki 后台工单列表、并发池状态与站点凭据概览"""
    from src.providers.agent_runtime import board, dispatcher
    from src.providers.mediawiki import list_sites

    bundles, total = await board.list_tickets(
        scope_id=scope_id or None,
        status=ticket_status,
        site=site or None,
        limit=limit,
        offset=offset,
    )
    return WikiTicketList(
        items=[_ticket_summary(b) for b in bundles],
        total=total,
        pool=WorkerPoolStatus(**dispatcher.pool_status()),
        sites=[
            WikiSiteStatus(
                key=key,
                name=cfg.name,
                api_url=cfg.api_url,
                has_credentials=cfg.has_credentials,
                sandbox_prefix=cfg.sandbox_prefix,
            )
            for key, cfg in list_sites().items()
        ],
    )


@router.get("/tickets/{ticket_id}")
async def get_wiki_ticket(ticket_id: int) -> WikiTicketDetail:
    """单张工单的完整详情、报告历史、Worker 工具轨迹与草稿 Diff"""
    from src.providers.agent_runtime import board

    bundle = await board.get_ticket_bundle(ticket_id)
    if bundle is None:
        raise not_found(f"工单 #{ticket_id} ")
    return _ticket_detail(bundle)


@router.get("/events", include_in_schema=False)
async def wiki_ticket_events() -> StreamingResponse:
    """工单状态变更 SSE 实时流"""
    from src.providers.agent_runtime import dispatcher

    async def _stream() -> AsyncIterator[str]:
        yield 'data: {"event":"connected"}\n\n'
        async for payload in dispatcher.events.subscribe():
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return StreamingResponse(_stream(), media_type="text/event-stream")


class TellTicketIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)


@router.post("/tickets/{ticket_id}/tell")
async def tell_wiki_ticket(
    ticket_id: int, body: TellTicketIn, admin: CurrentAdmin
) -> WikiTicketDetail:
    """向运行中的 Worker 补充指令，或带修改意见冷续原工单"""
    from src.providers.agent_runtime import board, dispatcher

    bundle = await board.get_ticket_bundle(ticket_id)
    if bundle is None:
        raise not_found(f"工单 #{ticket_id} ")
    try:
        await dispatcher.tell(ticket_id, body.message, actor=actor(admin))
    except LookupError as e:
        raise not_found(str(e)) from e
    except RuntimeError as e:
        raise conflict(str(e)) from e
    await audit(
        actor(admin),
        "wiki",
        "tell",
        {"ticket_id": ticket_id, "message": body.message[:200]},
    )
    updated = await board.get_ticket_bundle(ticket_id)
    if updated is None:
        raise not_found(f"工单 #{ticket_id} ")
    return _ticket_detail(updated)


class RetryTicketIn(BaseModel):
    instruction: str | None = Field(default=None, max_length=4000)


@router.post("/tickets/{ticket_id}/retry")
async def retry_wiki_ticket(
    ticket_id: int, body: RetryTicketIn, admin: CurrentAdmin
) -> WikiTicketDetail:
    """使用人工保留槽接续一张工单"""
    from src.providers.agent_runtime import board, dispatcher

    try:
        await dispatcher.retry(
            ticket_id, instruction=body.instruction, actor=actor(admin)
        )
    except LookupError as e:
        raise not_found(str(e)) from e
    except RuntimeError as e:
        raise conflict(str(e)) from e
    await audit(
        actor(admin),
        "wiki",
        "retry",
        {"ticket_id": ticket_id, "instruction": (body.instruction or "")[:200]},
    )
    updated = await board.get_ticket_bundle(ticket_id)
    if updated is None:
        raise not_found(f"工单 #{ticket_id} ")
    return _ticket_detail(updated)


class ReasonIn(BaseModel):
    reason: str = Field(default="", max_length=500)


@router.post("/tickets/{ticket_id}/cancel")
async def cancel_wiki_ticket(
    ticket_id: int, body: ReasonIn, admin: CurrentAdmin
) -> WikiTicketDetail:
    """取消工单（保留上下文，可随时接续）"""
    from src.providers.agent_runtime import board, dispatcher

    ok = await dispatcher.cancel(
        ticket_id,
        reason=body.reason or f"由后台管理员 {admin.login} 取消",
        actor=actor(admin),
    )
    if not ok:
        raise not_found(f"工单 #{ticket_id} ")
    await audit(actor(admin), "wiki", "cancel", {"ticket_id": ticket_id})
    updated = await board.get_ticket_bundle(ticket_id)
    if updated is None:
        raise not_found(f"工单 #{ticket_id} ")
    return _ticket_detail(updated)


@router.post("/tickets/{ticket_id}/reject")
async def reject_wiki_ticket(
    ticket_id: int, body: ReasonIn, admin: CurrentAdmin
) -> WikiTicketDetail:
    """驳回工单下的全部待审草稿并关闭工单"""
    from src.providers.agent_runtime import board, dispatcher, permissions

    try:
        await permissions.reject_ticket_drafts(
            ticket_id,
            actor_id=admin.login,
            actor_label=admin.name or admin.login,
            reason=body.reason,
            bypass_scope_check=True,
        )
    except LookupError as e:
        raise not_found(str(e)) from e
    dispatcher.events.publish("rejected", ticket_id)
    await audit(
        actor(admin),
        "wiki",
        "reject",
        {"ticket_id": ticket_id, "reason": body.reason},
    )
    updated = await board.get_ticket_bundle(ticket_id)
    if updated is None:
        raise not_found(f"工单 #{ticket_id} ")
    return _ticket_detail(updated)


class CommitDraftIn(BaseModel):
    override_text: str | None = None
    """若管理员在后台微调了 Wikitext，以微调后的全文提交"""
    override_summary: str | None = Field(default=None, max_length=450)


class CommitDraftOut(BaseModel):
    draft: TicketDraftDetail
    new_rev_id: int | None
    url: str
    nochange: bool


@router.post("/drafts/{draft_id}/commit")
async def commit_wiki_draft(
    draft_id: int, body: CommitDraftIn, admin: CurrentAdmin
) -> CommitDraftOut:
    """WebUI 管理员直接批准（可带微调正文）并确定性写入 MediaWiki"""
    from src.providers.agent_runtime import dispatcher, permissions
    from src.providers.mediawiki import (
        EditConflictError,
        MediaWikiError,
        NamespaceDeniedError,
    )

    try:
        draft, edit_res = await permissions.commit_draft(
            draft_id,
            actor_id=admin.login,
            actor_label=admin.name or admin.login,
            is_super=True,
            bypass_scope_check=True,
            override_text=body.override_text,
            override_summary=body.override_summary,
        )
    except LookupError as e:
        raise not_found(str(e)) from e
    except ValueError as e:
        raise bad_request(str(e)) from e
    except EditConflictError as e:
        raise conflict(f"页面已被他人更新，发生编辑冲突：{e}") from e
    except NamespaceDeniedError as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e)) from e
    except MediaWikiError as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e

    dispatcher.events.publish("committed", draft.ticket_id)
    await audit(
        actor(admin),
        "wiki",
        "commit_draft",
        {
            "ticket_id": draft.ticket_id,
            "draft_id": draft.id,
            "site": draft.site,
            "page": draft.page_title,
            "new_rev_id": edit_res.new_rev_id,
        },
    )
    return CommitDraftOut(
        draft=_draft_detail(draft),
        new_rev_id=edit_res.new_rev_id,
        url=edit_res.url,
        nochange=edit_res.nochange,
    )


# ---------- 工作区与审批人 ----------


class WikiWorkspaceOut(BaseModel):
    scope_id: str
    label: str
    platform: str
    default_site: str | None
    wiki_enabled: bool
    allow_sandbox: bool
    allow_direct_write: bool
    allow_proactive_notify: bool
    extra_instructions: str
    updated_at: datetime


class WikiWorkspaceIn(BaseModel):
    label: str = Field(default="", max_length=128)
    platform: str = Field(default="qq", max_length=32)
    default_site: str | None = None
    wiki_enabled: bool = True
    allow_sandbox: bool = True
    allow_direct_write: bool = True
    allow_proactive_notify: bool = False
    extra_instructions: str = Field(default="", max_length=4000)


def _ws_out(ws: Any) -> WikiWorkspaceOut:
    return WikiWorkspaceOut(
        scope_id=ws.scope_id,
        label=ws.label,
        platform=ws.platform,
        default_site=ws.default_site,
        wiki_enabled=ws.wiki_enabled,
        allow_sandbox=ws.allow_sandbox,
        allow_direct_write=ws.allow_direct_write,
        allow_proactive_notify=ws.allow_proactive_notify,
        extra_instructions=ws.extra_instructions,
        updated_at=aware(ws.updated_at),
    )


@router.get("/workspaces")
async def list_wiki_workspaces() -> list[WikiWorkspaceOut]:
    """已登记的群/会话 Wiki 工作区配置"""
    from src.providers.agent_runtime import board

    return [_ws_out(w) for w in await board.list_workspaces()]


@router.put("/workspaces/{scope_id}")
async def put_wiki_workspace(
    scope_id: str, body: WikiWorkspaceIn, admin: CurrentAdmin
) -> WikiWorkspaceOut:
    """新增或更新群 Wiki 工作区配置"""
    from src.providers.agent_runtime import board
    from src.providers.mediawiki import resolve_site_key

    site = body.default_site
    if site and site not in {"both"}:
        try:
            site = resolve_site_key(site)
        except KeyError as e:
            raise bad_request(str(e)) from e
    ws = await board.upsert_workspace(
        scope_id,
        label=body.label,
        platform=body.platform,
        default_site=site or None,
        wiki_enabled=body.wiki_enabled,
        allow_sandbox=body.allow_sandbox,
        allow_direct_write=body.allow_direct_write,
        allow_proactive_notify=body.allow_proactive_notify,
        extra_instructions=body.extra_instructions,
    )
    await audit(
        actor(admin),
        "wiki",
        "upsert_workspace",
        {"scope_id": scope_id, "label": ws.label, "default_site": ws.default_site},
    )
    return _ws_out(ws)


@router.delete("/workspaces/{scope_id}")
async def delete_wiki_workspace(scope_id: str, admin: CurrentAdmin) -> Ok:
    """删除群工作区配置"""
    from src.providers.agent_runtime import board

    if not await board.delete_workspace(scope_id):
        raise not_found(f"工作区 {scope_id} ")
    await audit(actor(admin), "wiki", "delete_workspace", {"scope_id": scope_id})
    return Ok()


class WikiApproverOut(BaseModel):
    id: int
    scope_id: str
    user_id: str
    display_name: str
    wiki_username: str
    sites: list[str]
    status: str
    added_by: str
    created_at: datetime


class WikiApproverIn(BaseModel):
    scope_id: str = Field(min_length=1, max_length=128)
    user_id: str = Field(min_length=1, max_length=128)
    display_name: str = Field(default="", max_length=128)
    wiki_username: str = Field(default="", max_length=128)
    sites: list[str] = Field(default_factory=lambda: ["*"])
    status: Literal["active", "pending"] = "active"


def _approver_out(a: Any) -> WikiApproverOut:
    return WikiApproverOut(
        id=a.id,
        scope_id=a.scope_id,
        user_id=a.user_id,
        display_name=a.display_name,
        wiki_username=a.wiki_username,
        sites=list(a.sites or ["*"]),
        status=a.status,
        added_by=a.added_by,
        created_at=aware(a.created_at),
    )


@router.get("/approvers")
async def list_wiki_approvers(
    scope_id: Annotated[str | None, Query()] = None,
) -> list[WikiApproverOut]:
    """群内 Wiki 写入审批人名单（含待确认申请）"""
    from src.providers.agent_runtime import permissions

    return [
        _approver_out(a) for a in await permissions.list_approvers(scope_id=scope_id)
    ]


@router.post("/approvers")
async def upsert_wiki_approver(
    body: WikiApproverIn, admin: CurrentAdmin
) -> WikiApproverOut:
    """添加、更新或激活一名 Wiki 写入审批人"""
    from src.providers.agent_runtime import permissions
    from src.providers.mediawiki import resolve_site_key

    try:
        normalized_sites = [
            "*" if s.strip() in {"*", "all"} else resolve_site_key(s)
            for s in (body.sites or ["*"])
        ]
    except KeyError as e:
        raise bad_request(str(e)) from e
    row = await permissions.upsert_approver(
        scope_id=body.scope_id.strip(),
        user_id=body.user_id.strip(),
        display_name=body.display_name.strip(),
        wiki_username=body.wiki_username.strip(),
        sites=normalized_sites,
        status=body.status,
        added_by=actor(admin),
    )
    await audit(
        actor(admin),
        "wiki",
        "upsert_approver",
        {
            "scope_id": row.scope_id,
            "user_id": row.user_id,
            "sites": row.sites,
            "status": row.status,
        },
    )
    return _approver_out(row)


@router.delete("/approvers/{approver_id}")
async def delete_wiki_approver(approver_id: int, admin: CurrentAdmin) -> Ok:
    """撤销审批人权限"""
    from src.providers.agent_runtime import permissions

    if not await permissions.remove_approver(approver_id):
        raise not_found(f"审批人 #{approver_id} ")
    await audit(actor(admin), "wiki", "delete_approver", {"id": approver_id})
    return Ok()


# ---------- Wiki 规范库（L1/L2） ----------


class WikiRuleOut(BaseModel):
    id: int
    site: str
    slug: str
    title: str
    content: str
    status: str
    source: str
    created_by: str
    updated_at: datetime


class WikiRuleIn(BaseModel):
    site: str = Field(min_length=1, max_length=32)
    slug: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=256)
    content: str = Field(min_length=1, max_length=20000)
    status: Literal["candidate", "active", "superseded"] = "active"


class WikiRuleStatusIn(BaseModel):
    status: Literal["candidate", "active", "superseded"]


def _rule_out(r: Any) -> WikiRuleOut:
    return WikiRuleOut(
        id=r.id,
        site=r.site,
        slug=r.slug,
        title=r.title,
        content=r.content,
        status=r.status,
        source=r.source,
        created_by=r.created_by,
        updated_at=aware(r.updated_at),
    )


@router.get("/rules")
async def list_wiki_rules(
    site: Annotated[str | None, Query()] = None,
    rule_status: Annotated[str | None, Query(alias="status")] = None,
) -> list[WikiRuleOut]:
    """列出分站点 Wiki 编辑规范（含待审核候选与已激活正式规则）"""
    from src.providers.agent_runtime import rules

    rows = await rules.list_rules(site=site or None, status=rule_status or None)
    return [_rule_out(r) for r in rows]


@router.post("/rules")
async def save_wiki_rule(body: WikiRuleIn, admin: CurrentAdmin) -> WikiRuleOut:
    """新建或更新一条 Wiki 编辑规范"""
    from src.providers.agent_runtime import rules
    from src.providers.mediawiki import resolve_site_key

    try:
        site = (
            "all"
            if body.site.strip().lower() in {"all", "*", "both"}
            else resolve_site_key(body.site)
        )
    except KeyError as e:
        raise bad_request(str(e)) from e
    row = await rules.save_rule(
        site=site,
        slug=body.slug,
        title=body.title,
        content=body.content,
        status=body.status,
        created_by=actor(admin),
    )
    await audit(
        actor(admin),
        "wiki",
        "save_rule",
        {"site": row.site, "slug": row.slug, "status": row.status},
    )
    return _rule_out(row)


@router.patch("/rules/{rule_id}/status")
async def set_wiki_rule_status(
    rule_id: int, body: WikiRuleStatusIn, admin: CurrentAdmin
) -> WikiRuleOut:
    """激活待审候选规则或作废旧规则"""
    from src.providers.agent_runtime import rules

    row = await rules.update_rule_status(rule_id, body.status)
    if row is None:
        raise not_found(f"规范 #{rule_id} ")
    await audit(
        actor(admin),
        "wiki",
        "rule_status",
        {"id": rule_id, "slug": row.slug, "status": body.status},
    )
    return _rule_out(row)
