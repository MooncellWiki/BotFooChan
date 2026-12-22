"""供 Pi 容器内 CLI 回调的受控内网网关（挂载在 ``/internal/agent-runtime``）。

安全设计（Fail-Closed）：
- 所有端点均要求携带当前运行中票据的一次性 256-bit Bearer Token；
  Token 仅存内存，单轮 Pi 执行结束后立即吊销，且严格绑定单张 ``ticket_id``；
- MediaWiki 凭据永不离开 BotFooChan 主进程，容器仅能调用只读白名单代理与
  ``drafts`` / ``reports`` 接口，物理上无法绕过审批直写主空间。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import secrets
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, status
import nonebot
from nonebot import logger
from pydantic import BaseModel, Field

from src.providers import web_fetch
from src.providers.mediawiki import MediaWikiError, get_client, resolve_site_key

from . import board, rules

GATEWAY_PATH = "/internal/agent-runtime"


@dataclass
class WorkerOutcome:
    """记录单轮 Worker 通过 report/draft 工具主动上报的显式状态。"""

    submitted_draft_ids: list[int] = field(default_factory=list)
    reported_ready: str | None = None
    reported_blocked_summary: str | None = None
    reported_blocked_question: str | None = None


@dataclass
class TicketGatewaySession:
    ticket_id: int
    default_site: str | None
    outcome: WorkerOutcome
    token: str
    revoked: bool = False


_sessions: dict[str, TicketGatewaySession] = {}
_installed = False


def issue_ticket_session(
    ticket_id: int,
    *,
    default_site: str | None,
    outcome: WorkerOutcome,
) -> TicketGatewaySession:
    # 同一票据同时仅允许存在一个活跃网关会话，避免旧轮残留请求污染新轮/retry
    for old_token, old_session in list(_sessions.items()):
        if old_session.ticket_id == ticket_id:
            old_session.revoked = True
            _sessions.pop(old_token, None)
    token = secrets.token_urlsafe(32)
    session = TicketGatewaySession(
        ticket_id=ticket_id,
        default_site=default_site,
        outcome=outcome,
        token=token,
    )
    _sessions[token] = session
    return session


def revoke_ticket_session(token: str) -> None:
    session = _sessions.pop(token, None)
    if session is not None:
        session.revoked = True


def is_session_active(session: TicketGatewaySession) -> bool:
    return not session.revoked and _sessions.get(session.token) is session


def _require_session(
    authorization: str | None = Header(default=None),
) -> TicketGatewaySession:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "缺少工单网关 Bearer Token")
    provided = authorization.removeprefix("Bearer ").strip()
    for token, session in list(_sessions.items()):
        if not session.revoked and secrets.compare_digest(provided, token):
            return session
    raise HTTPException(status.HTTP_403_FORBIDDEN, "工单网关 Token 无效或已失效")


def _resolve_site(site: str | None, session: TicketGatewaySession) -> str:
    chosen = (site or session.default_site or "").strip()
    if not chosen:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "请通过 --site 指定 Wiki 站点（mooncell 或 prts）",
        )
    try:
        return resolve_site_key(chosen)
    except KeyError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e


# ---------- 请求体模型 ----------


class SiteOnlyIn(BaseModel):
    site: str | None = None


class PageIn(BaseModel):
    site: str | None = None
    title: str = Field(min_length=1)


class SearchIn(BaseModel):
    site: str | None = None
    query: str = Field(min_length=1)
    namespace: int | None = None
    limit: int = Field(default=15, ge=1, le=50)


class RevisionsIn(BaseModel):
    site: str | None = None
    title: str = Field(min_length=1)
    limit: int = Field(default=20, ge=1, le=50)


class LinksIn(BaseModel):
    site: str | None = None
    title: str = Field(min_length=1)
    transclusions_only: bool = False
    namespace: int | None = None
    limit: int = Field(default=50, ge=1, le=100)


class RecentIn(BaseModel):
    site: str | None = None
    namespace: int | None = None
    limit: int = Field(default=30, ge=1, le=100)


class CategoryIn(BaseModel):
    site: str | None = None
    category: str = Field(min_length=1)
    limit: int = Field(default=100, ge=1, le=200)


class ParseIn(BaseModel):
    site: str | None = None
    title: str = Field(min_length=1)
    wikitext: str
    include_html: bool = False


class RawApiIn(BaseModel):
    site: str | None = None
    action: str = Field(min_length=1)
    method: Literal["GET", "POST"] = "GET"
    params: dict[str, Any] = Field(default_factory=dict)


class DraftSubmitIn(BaseModel):
    site: str | None = None
    page_title: str = Field(min_length=1)
    proposed_wikitext: str = Field(min_length=1)
    edit_summary: str = Field(min_length=1, max_length=480)
    save_sandbox: bool | None = None
    expected_base_rev_id: int | None = None
    expect_added: int | None = None
    expect_removed: int | None = None
    max_removed: int | None = None


class ReportIn(BaseModel):
    kind: Literal["progress", "blocked", "ready"]
    summary: str = Field(min_length=1)
    question: str | None = None


class WebFetchIn(BaseModel):
    url: str = Field(min_length=1)
    use_browser: bool = False
    is_pdf: bool = False
    max_chars: int = Field(default=40000, ge=500, le=200000)


def build_gateway_app() -> FastAPI:
    """构建挂载在 ``/internal/agent-runtime`` 的内部受控子应用。"""
    api = FastAPI(
        title="BotFooChan Internal Agent Gateway",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @api.post("/mw/whoami")
    async def mw_whoami(
        body: SiteOnlyIn,
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        s = _resolve_site(body.site, session)
        try:
            return await get_client(s).whoami()
        except MediaWikiError as e:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e

    @api.post("/mw/page")
    async def mw_get_page(
        body: PageIn,
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        s = _resolve_site(body.site, session)
        try:
            page = await get_client(s).get_page(body.title)
        except MediaWikiError as e:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e
        return {
            "site": page.site,
            "title": page.title,
            "page_id": page.page_id,
            "namespace": page.namespace,
            "exists": page.exists,
            "rev_id": page.rev_id,
            "timestamp": page.timestamp,
            "content_model": page.content_model,
            "url": page.url,
            "line_count": len(page.content.splitlines()) if page.exists else 0,
            "content": page.content,
        }

    @api.post("/mw/search")
    async def mw_search(
        body: SearchIn,
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        s = _resolve_site(body.site, session)
        try:
            hits = await get_client(s).search(
                body.query, namespace=body.namespace, limit=body.limit
            )
        except MediaWikiError as e:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e
        return {
            "site": s,
            "results": [
                {
                    "title": h.title,
                    "page_id": h.page_id,
                    "size": h.size,
                    "timestamp": h.timestamp,
                    "snippet": h.snippet,
                }
                for h in hits
            ],
        }

    @api.post("/mw/revisions")
    async def mw_revisions(
        body: RevisionsIn,
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        s = _resolve_site(body.site, session)
        try:
            revs = await get_client(s).get_revisions(body.title, limit=body.limit)
        except MediaWikiError as e:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e
        return {
            "site": s,
            "title": body.title,
            "revisions": [
                {
                    "rev_id": r.rev_id,
                    "parent_id": r.parent_id,
                    "user": r.user,
                    "timestamp": r.timestamp,
                    "size": r.size,
                    "comment": r.comment,
                }
                for r in revs
            ],
        }

    @api.post("/mw/links")
    async def mw_links(
        body: LinksIn,
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        s = _resolve_site(body.site, session)
        try:
            pages = await get_client(s).what_links_here(
                body.title,
                transclusions_only=body.transclusions_only,
                namespace=body.namespace,
                limit=body.limit,
            )
        except MediaWikiError as e:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e
        return {"site": s, "target": body.title, "count": len(pages), "pages": pages}

    @api.post("/mw/recent")
    async def mw_recent(
        body: RecentIn,
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        s = _resolve_site(body.site, session)
        try:
            rows = await get_client(s).recent_changes(
                limit=body.limit, namespace=body.namespace
            )
        except MediaWikiError as e:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e
        return {
            "site": s,
            "changes": [
                {
                    "title": r.title,
                    "ns": r.namespace,
                    "type": r.change_type,
                    "rev_id": r.rev_id,
                    "old_rev_id": r.old_rev_id,
                    "user": r.user,
                    "timestamp": r.timestamp,
                    "comment": r.comment,
                    "bot": r.bot,
                }
                for r in rows
            ],
        }

    @api.post("/mw/category")
    async def mw_category(
        body: CategoryIn,
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        s = _resolve_site(body.site, session)
        try:
            members = await get_client(s).category_members(
                body.category, limit=body.limit
            )
        except MediaWikiError as e:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e
        return {"site": s, "category": body.category, "members": members}

    @api.post("/mw/parse")
    async def mw_parse(
        body: ParseIn,
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        s = _resolve_site(body.site, session)
        try:
            res = await get_client(s).parse_wikitext(body.title, body.wikitext)
        except MediaWikiError as e:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e
        out: dict[str, Any] = {
            "site": s,
            "ok": res.ok,
            "title": res.title,
            "lua_errors": res.lua_errors,
            "warnings": res.warnings,
            "missing_links": res.missing_links,
            "categories": res.categories,
            "templates_count": len(res.templates),
        }
        if body.include_html:
            out["html"] = res.html_preview
        return out

    @api.post("/mw/api")
    async def mw_raw_api(
        body: RawApiIn,
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        s = _resolve_site(body.site, session)
        try:
            return await get_client(s).raw_read_api(
                body.action, body.params, method=body.method
            )
        except MediaWikiError as e:
            code = (
                status.HTTP_403_FORBIDDEN
                if e.code in {"action_denied", "param_denied"}
                else status.HTTP_502_BAD_GATEWAY
            )
            raise HTTPException(code, str(e)) from e

    @api.get("/rules")
    async def list_active_rules(
        site: str | None = Query(default=None),
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        s = _resolve_site(site, session) if site else session.default_site
        rows = await rules.list_rules(site=s, status="active")
        return {
            "rules": [{"site": r.site, "slug": r.slug, "title": r.title} for r in rows]
        }

    @api.get("/rules/{slug}")
    async def read_active_rule(
        slug: str,
        site: str | None = Query(default=None),
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        s = _resolve_site(site, session) if site else (session.default_site or "all")
        row = await rules.get_rule(s, slug)
        if row is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f"未找到已激活的规范 {s}/{slug}"
            )
        return {
            "site": row.site,
            "slug": row.slug,
            "title": row.title,
            "content": row.content,
        }

    @api.post("/drafts")
    async def submit_draft(
        body: DraftSubmitIn,
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        s = _resolve_site(body.site, session)
        try:
            draft = await board.create_draft(
                session.ticket_id,
                site=s,
                page_title=body.page_title,
                proposed_text=body.proposed_wikitext,
                edit_summary=body.edit_summary,
                save_to_sandbox=body.save_sandbox,
                expected_base_rev_id=body.expected_base_rev_id,
                expect_added=body.expect_added,
                expect_removed=body.expect_removed,
                max_removed=body.max_removed,
                require_open=True,
                assert_active=lambda: is_session_active(session),
            )
        except board.TicketClosedError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
        except LookupError as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
        except ValueError as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from e
        except MediaWikiError as e:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e

        if (
            is_session_active(session)
            and draft.id not in session.outcome.submitted_draft_ids
        ):
            session.outcome.submitted_draft_ids.append(draft.id)
        logger.info(
            f"Pi Worker 提交草稿 #{draft.id}（票据 #{session.ticket_id}）："
            f"[{s}] {draft.page_title} "
            f"+{draft.added_lines}/-{draft.removed_lines} parse_ok={draft.parse_ok}"
        )
        return {
            "draft_id": draft.id,
            "site": draft.site,
            "page_title": draft.page_title,
            "base_rev_id": draft.base_rev_id,
            "added_lines": draft.added_lines,
            "removed_lines": draft.removed_lines,
            "parse_ok": draft.parse_ok,
            "lua_errors": draft.lua_errors,
            "parse_warnings": draft.parse_warnings,
            "sandbox_title": draft.sandbox_title,
            "sandbox_url": draft.sandbox_url,
            "note": (
                "parse 校验存在错误，请务必修复后重新提交 wiki-draft submit！"
                if not draft.parse_ok
                else "草稿已落库等待审批，全部完成后请执行 wiki-report ready 结单。"
            ),
        }

    @api.get("/drafts")
    async def list_ticket_drafts(
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        bundle = await board.get_ticket_bundle(session.ticket_id)
        if bundle is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "票据不存在")
        return {
            "ticket_id": session.ticket_id,
            "drafts": [
                {
                    "draft_id": d.id,
                    "site": d.site,
                    "page_title": d.page_title,
                    "status": d.status,
                    "base_rev_id": d.base_rev_id,
                    "added_lines": d.added_lines,
                    "removed_lines": d.removed_lines,
                    "parse_ok": d.parse_ok,
                    "lua_errors": d.lua_errors,
                    "sandbox_url": d.sandbox_url,
                }
                for d in bundle.drafts
            ],
        }

    @api.delete("/drafts/{draft_id}")
    async def withdraw_ticket_draft(
        draft_id: int,
        reason: str = Query(default=""),
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        try:
            draft = await board.withdraw_draft(
                session.ticket_id,
                draft_id,
                reason=reason,
                actor="worker",
                require_open=True,
                assert_active=lambda: is_session_active(session),
            )
        except LookupError as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
        except ValueError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
        if (
            is_session_active(session)
            and draft_id in session.outcome.submitted_draft_ids
        ):
            session.outcome.submitted_draft_ids.remove(draft_id)
        return {
            "ok": True,
            "draft_id": draft.id,
            "page_title": draft.page_title,
            "status": draft.status,
        }

    @api.post("/reports")
    async def submit_report(
        body: ReportIn,
        session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        def _active_check() -> bool:
            return is_session_active(session)

        try:
            if body.kind == "progress":
                row = await board.add_report(
                    session.ticket_id,
                    kind="progress",
                    summary=body.summary,
                    actor="worker",
                    require_open=True,
                    assert_active=_active_check,
                )
                return {"ok": True, "report_id": row.id, "kind": row.kind}

            if body.kind == "blocked":
                if not (body.question and body.question.strip()):
                    raise HTTPException(
                        status.HTTP_422_UNPROCESSABLE_ENTITY,
                        "blocked 报告必须提供 question",
                    )
                row = await board.add_report(
                    session.ticket_id,
                    kind="blocked",
                    summary=body.summary,
                    question=body.question,
                    actor="worker",
                    outcome="blocked",
                    mark_undelivered=True,
                    require_open=True,
                    assert_active=_active_check,
                )
                if is_session_active(session):
                    session.outcome.reported_blocked_summary = body.summary.strip()
                    session.outcome.reported_blocked_question = body.question.strip()
                return {"ok": True, "report_id": row.id, "kind": row.kind}

            # ready
            row = await board.add_report(
                session.ticket_id,
                kind="ready",
                summary=body.summary,
                actor="worker",
                outcome=(
                    "waiting_approval"
                    if session.outcome.submitted_draft_ids
                    else "ready"
                ),
                mark_undelivered=True,
                require_open=True,
                assert_active=_active_check,
            )
            if is_session_active(session):
                session.outcome.reported_ready = body.summary.strip()
            return {"ok": True, "report_id": row.id, "kind": row.kind}
        except board.TicketClosedError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
        except LookupError as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e

    @api.post("/web/fetch")
    async def fetch_web(
        body: WebFetchIn,
        _session: TicketGatewaySession = Depends(_require_session),
    ) -> dict[str, Any]:
        try:
            if body.is_pdf:
                text = await web_fetch.fetch_pdf(body.url, max_chars=body.max_chars)
            else:
                text = await web_fetch.fetch_webpage(
                    body.url,
                    max_chars=body.max_chars,
                    use_browser=body.use_browser,
                )
            return {"url": body.url, "text": text}
        except ValueError as e:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e
        except Exception as e:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e

    return api


def install_gateway() -> None:
    """将内部工单网关挂载到 NoneBot 的 FastAPI 主应用上（幂等）。"""
    global _installed
    if _installed:
        return
    try:
        app = nonebot.get_app()
    except ValueError:
        # 仅在静态导出 OpenAPI 或无 FastAPI 驱动的脚本场景下跳过
        return
    if not isinstance(app, FastAPI):
        return
    app.mount(GATEWAY_PATH, build_gateway_app())
    _installed = True
    logger.info(f"SuperAgent 内部工单网关已挂载在 {GATEWAY_PATH}")
