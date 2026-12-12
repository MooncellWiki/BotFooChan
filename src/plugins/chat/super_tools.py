"""Super 会话的工具装配：编排、审批（代码层硬鉴权）与轻量即时查询。

能力边界（借鉴 Super-110）：
- Super **不持有** 任意 Wikitext 写入工具，也不自己做多步重型调研；
- 复杂 Wiki 查证/起草/模板巡检一律通过 ``dispatch_wiki_task`` 派给后台 Worker；
- ``approve_wiki_draft`` / ``reject_wiki_draft`` 走确定性执行层
  ``permissions.commit_draft``，由 Python 代码强制校验超管或本群
  ``WikiApprover`` 权限，并使用落盘草稿与 ``baserevid`` 乐观锁；
- 整合原 ``fgo_server_status``、``nbnhhsh``、``torappu`` 查询与超管重跑能力。
"""

from dataclasses import dataclass
import json
from typing import Any

from nonebot import logger
from pydantic_ai import Agent, ModelRetry

from src.providers.agent_runtime import (
    board,
    dispatcher,
    permissions,
    rules,
    stage,
)
from src.providers.gamedata import fgo_data, fgo_status, torappu
from src.providers.mediawiki import (
    EditConflictError,
    MediaWikiError,
    get_client,
    resolve_site_key,
)

from . import nbnhhsh

# 排版时保持精简，隐藏内部运维/编排杂项工具（保留显式检索结果供展示）
HIDDEN_TOOL_NAMES = frozenset(
    {
        "ticket_status",
        "peek_worker",
        "tell_worker",
        "cancel_ticket",
        "retry_ticket",
        "propose_wiki_rule",
        "request_approver_access",
    }
)


@dataclass(frozen=True)
class SuperToolContext:
    scope_id: str
    adapter: str
    bot_id: str
    target_json: dict[str, Any]
    user_id: str
    user_name: str
    trigger_msg_id: str
    default_site: str | None
    wiki_enabled: bool
    context_snapshot: str
    referenced_ticket_id: int | None


def _dump(data: Any, *, limit: int = 8000) -> str:
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if len(text) > limit:
        return text[:limit] + "\n...[结果过长已截断]"
    return text


def register(agent: Agent[Any, Any], ctx: SuperToolContext) -> None:
    """把 Super 的编排、审批与轻量查询工具注册到当前对话 Agent 上。"""

    def _resolve_ticket_id(ticket_id: int | None) -> int:
        chosen = ticket_id if ticket_id is not None else ctx.referenced_ticket_id
        if chosen is None:
            raise ModelRetry(
                "请明确提供 ticket_id（工单编号），或先调 ticket_status 查看"
            )
        return chosen

    # ---------- 1. Super-110 票据编排工具 ----------

    @agent.tool_plain
    async def dispatch_wiki_task(
        title: str,
        goal: str,
        site: str | None = None,
        priority: str = "normal",
    ) -> str:
        """把多步查证、核对解包、模板巡检或起草/修改 Wiki 页面的重活派给后台 Worker。

        适合派单的场景：
        - 修改或新建 Mooncell (fgo.wiki) / PRTS (prts.wiki) 词条与模板草稿；
        - 需连续查多个 Wiki 页面、修订历史、模板嵌入引用或核对解包差异；
        - 需读取外部公告链接/PDF 并整理成 Wikitext。

        派单后立即返回票据号，不要阻塞等待，先简短告知群友「已接单 #号、正在处理」。

        Args:
            title: 不超过 32 字的简短任务标题。
            goal: 清晰完整的任务目标、目标页面名（如有）与核对/修改要求。
            site: 目标站点（mooncell 或 prts），不填则沿用本群默认站点。
            priority: 优先级（urgent / normal / low），默认 normal。
        """
        if not ctx.wiki_enabled:
            return (
                "本群工作区当前未启用后台 Wiki Worker 派单（请联系管理员在后台开启）。"
            )
        try:
            chosen_site = resolve_site_key(site) if site else ctx.default_site
        except KeyError as e:
            raise ModelRetry(str(e)) from e

        try:
            ticket = await dispatcher.dispatch(
                scope_id=ctx.scope_id,
                adapter=ctx.adapter,
                bot_id=ctx.bot_id,
                target_json=ctx.target_json,
                requester_id=ctx.user_id,
                requester_name=ctx.user_name,
                title=title,
                goal=goal,
                context_text=ctx.context_snapshot,
                site=chosen_site,
                priority=priority,
                trigger_msg_id=ctx.trigger_msg_id,
            )
        except Exception as e:
            raise ModelRetry(f"派单失败：{e}") from e

        pool = dispatcher.pool_status()
        return _dump(
            {
                "ok": True,
                "ticket_id": ticket.id,
                "title": ticket.title,
                "site": ticket.site,
                "pool": pool,
            }
        )

    @agent.tool_plain
    async def ticket_status(ticket_id: int | None = None) -> str:
        """查看本群活跃工单列表，或查看指定工单的详细进展、草稿 Diff 摘要与报错。"""
        if ticket_id is None:
            bundles, _ = await board.list_tickets(
                scope_id=ctx.scope_id, status="open", limit=15
            )
            return _dump(
                [
                    {
                        "ticket_id": b.ticket.id,
                        "title": b.ticket.title,
                        "site": b.ticket.site,
                        "stage": b.stage,
                        "stage_label": stage.STAGE_LABELS[b.stage],
                        "delivered": b.ticket.delivered,
                        "latest_report": b.reports[-1].summary if b.reports else "",
                        "pending_drafts": [
                            {
                                "draft_id": d.id,
                                "site": d.site,
                                "page_title": d.page_title,
                                "added": d.added_lines,
                                "removed": d.removed_lines,
                                "parse_ok": d.parse_ok,
                            }
                            for d in b.drafts
                            if d.status in {"pending", "conflict"}
                        ],
                    }
                    for b in bundles
                ]
            )

        bundle = await board.get_ticket_bundle(ticket_id)
        if bundle is None or bundle.ticket.scope_id != ctx.scope_id:
            return f"本群未找到工单 #{ticket_id}。"
        t = bundle.ticket
        return _dump(
            {
                "ticket_id": t.id,
                "title": t.title,
                "goal": t.goal,
                "site": t.site,
                "status": t.status,
                "stage": bundle.stage,
                "stage_label": stage.STAGE_LABELS[bundle.stage],
                "stalled": t.stalled,
                "reports": [
                    {
                        "kind": r.kind,
                        "actor": r.actor,
                        "summary": r.summary,
                        "question": r.question,
                    }
                    for r in bundle.reports[-8:]
                ],
                "drafts": [
                    {
                        "draft_id": d.id,
                        "site": d.site,
                        "page_title": d.page_title,
                        "status": d.status,
                        "base_rev_id": d.base_rev_id,
                        "added": d.added_lines,
                        "removed": d.removed_lines,
                        "edit_summary": d.edit_summary,
                        "parse_ok": d.parse_ok,
                        "lua_errors": d.lua_errors,
                        "parse_warnings": d.parse_warnings,
                        "sandbox_url": d.sandbox_url,
                        "committed_url": d.committed_url,
                        "commit_error": d.commit_error,
                    }
                    for d in bundle.drafts
                ],
            }
        )

    @agent.tool_plain
    async def tell_worker(instruction: str, ticket_id: int | None = None) -> str:
        """向正在执行、等待回答或待审草稿需要修改的工单传递补充要求/修改意见。

        若工单正在运行，会在下一步边界无缝注入；若工单已暂停或处于待审状态，
        会自动以人工保留槽冷续原 Worker 会话按新要求重改。
        """
        tid = _resolve_ticket_id(ticket_id)
        bundle = await board.get_ticket_bundle(tid)
        if bundle is None or bundle.ticket.scope_id != ctx.scope_id:
            return f"本群未找到工单 #{tid}。"
        return await dispatcher.tell(
            tid, instruction, actor=f"{ctx.user_name}({ctx.user_id})"
        )

    @agent.tool_plain
    async def peek_worker(ticket_id: int | None = None) -> str:
        """偷看后台 Worker 最近几步调用了哪些工具、当前是否卡住。"""
        tid = _resolve_ticket_id(ticket_id)
        bundle = await board.get_ticket_bundle(tid)
        if bundle is None or bundle.ticket.scope_id != ctx.scope_id:
            return f"本群未找到工单 #{tid}。"
        return _dump(await dispatcher.peek(tid))

    @agent.tool_plain
    async def cancel_ticket(ticket_id: int | None = None, reason: str = "") -> str:
        """取消一张工单（历史会保留，之后仍可用 retry_ticket 接续）。"""
        tid = _resolve_ticket_id(ticket_id)
        bundle = await board.get_ticket_bundle(tid)
        if bundle is None or bundle.ticket.scope_id != ctx.scope_id:
            return f"本群未找到工单 #{tid}。"
        ok = await dispatcher.cancel(
            tid,
            reason=reason or f"由 {ctx.user_name} 取消",
            actor=f"{ctx.user_name}({ctx.user_id})",
        )
        return f"已取消工单 #{tid}。" if ok else f"取消工单 #{tid} 失败。"

    @agent.tool_plain
    async def retry_ticket(
        ticket_id: int | None = None, instruction: str | None = None
    ) -> str:
        """接续一张被取消、执行失败、发生编辑冲突或被暂停的工单。"""
        tid = _resolve_ticket_id(ticket_id)
        bundle = await board.get_ticket_bundle(tid)
        if bundle is None or bundle.ticket.scope_id != ctx.scope_id:
            return f"本群未找到工单 #{tid}。"
        try:
            await dispatcher.retry(
                tid,
                instruction=instruction,
                actor=f"{ctx.user_name}({ctx.user_id})",
            )
        except Exception as e:
            return f"接续工单 #{tid} 失败：{e}"
        return f"已使用保留槽接续工单 #{tid}。"

    # ---------- 2. 确定性审批与提交工具（代码层强制鉴权） ----------

    @agent.tool_plain
    async def approve_wiki_draft(
        ticket_id: int | None = None,
        draft_id: int | None = None,
        override_summary: str | None = None,
    ) -> str:
        """批准工单中的 Wiki 编辑草稿并直接调用 MediaWiki action=edit 写入站点。

        只有在发起本条消息的人明确表达「批准/通过/提交/写入」意图时才能调用。
        权限由系统底层代码强制核对（仅超管或本群已授权的编辑管理员有权通过），
        无需自行猜测权限。
        """
        tid = _resolve_ticket_id(ticket_id)
        bundle = await board.get_ticket_bundle(tid)
        if bundle is None or bundle.ticket.scope_id != ctx.scope_id:
            return f"本群未找到工单 #{tid}。"

        pending = [d for d in bundle.drafts if d.status in {"pending", "conflict"}]
        if not pending:
            return f"工单 #{tid} 当前没有待审批的草稿。"

        targets = (
            [d for d in pending if d.id == draft_id]
            if draft_id is not None
            else pending
        )
        if not targets:
            return f"工单 #{tid} 中未找到待审批草稿 #{draft_id}。"

        results: list[dict[str, Any]] = []
        for draft in targets:
            try:
                committed, edit_res = await permissions.commit_draft(
                    draft.id,
                    actor_id=ctx.user_id,
                    actor_label=ctx.user_name,
                    override_summary=override_summary,
                )
            except permissions.PermissionDeniedError as e:
                return f"权限不足，已拒绝写入：{e}"
            except EditConflictError as e:
                return (
                    f"提交 [{draft.site}]《{draft.page_title}》发生编辑冲突：{e}。"
                    f"请告知管理员可用「重试 #{tid}」让下属基于最新版本重新合并。"
                )
            except MediaWikiError as e:
                return f"写入 [{draft.site}]《{draft.page_title}》失败：{e}"

            dispatcher.events.publish("committed", tid)
            results.append(
                {
                    "draft_id": committed.id,
                    "site": committed.site,
                    "page_title": committed.page_title,
                    "new_rev_id": edit_res.new_rev_id,
                    "nochange": edit_res.nochange,
                    "url": edit_res.url,
                    "approved_by": committed.approved_by,
                }
            )
        return _dump({"ok": True, "ticket_id": tid, "committed": results})

    @agent.tool_plain
    async def reject_wiki_draft(ticket_id: int | None = None, reason: str = "") -> str:
        """驳回工单中的待审草稿并关闭该工单（需管理员、超管或发起人本人）。"""
        tid = _resolve_ticket_id(ticket_id)
        bundle = await board.get_ticket_bundle(tid)
        if bundle is None or bundle.ticket.scope_id != ctx.scope_id:
            return f"本群未找到工单 #{tid}。"
        try:
            count = await permissions.reject_ticket_drafts(
                tid,
                actor_id=ctx.user_id,
                actor_label=ctx.user_name,
                reason=reason,
            )
        except permissions.PermissionDeniedError as e:
            return f"权限不足：{e}"
        dispatcher.events.publish("rejected", tid)
        return f"已驳回工单 #{tid} 的 {count} 份草稿并关闭工单。"

    @agent.tool_plain
    async def propose_wiki_rule(site: str, slug: str, title: str, content: str) -> str:
        """把编辑在群里指出的 Wiki 模板约定/踩坑规范记录为「待审核候选规则」。

        候选规则不会立即生效，需管理员在后台确认后才进入 Worker 规范库，防止误记污染。

        Args:
            site: 站点（mooncell / prts / all）。
            slug: 简短英文或中文标识符（如 ``prts-module-format``）。
            title: 建议写成「当 <可观察条件> 时，<明确动作>」。
            content: 详细规范与示例。
        """
        s = (
            "all"
            if site.strip().lower() in {"all", "both", "通用"}
            else resolve_site_key(site)
        )
        row = await rules.propose_rule_candidate(
            site=s,
            slug=slug,
            title=title,
            content=content,
            created_by=f"{ctx.user_name}({ctx.user_id})",
        )
        return (
            f"已将规范候选 [{row.site}/{row.slug}] 写入后台待审核列表，"
            "管理员在 WebUI 激活后即对后续 Wiki Worker 生效。"
        )

    @agent.tool_plain
    async def request_approver_access(
        wiki_username: str = "", sites: str = "all"
    ) -> str:
        """群内管理员自助登记申请本群 Wiki 写入审批权限（提交后需超管确认激活）。"""
        if permissions.is_superuser(ctx.user_id):
            return (
                "你已经是 Bot 全局超管，默认拥有所有站点与命名空间的最高审批权，"
                "无需登记。"
            )
        parsed_sites = (
            ["*"]
            if sites.strip().lower() in {"", "all", "*", "both"}
            else [
                resolve_site_key(s)
                for s in sites.replace("，", ",").split(",")
                if s.strip()
            ]
        )
        row = await permissions.upsert_approver(
            scope_id=ctx.scope_id,
            user_id=ctx.user_id,
            display_name=ctx.user_name,
            wiki_username=wiki_username.strip(),
            sites=parsed_sites,
            status="pending",
            added_by="self-request",
        )
        return (
            f"已登记审批权限申请（记录 #{row.id}，用户 ID：{ctx.user_id}，"
            f"站点：{','.join(row.sites)}）。"
            f"请等待超管在后台确认或发 `/wiki 授权 {ctx.user_id}` 激活。"
        )

    # ---------- 3. 轻量 Wiki / FGO / Torappu / 合并工具（即时问答） ----------

    @agent.tool_plain
    async def mw_whoami(site: str | None = None) -> str:
        """检查机器人在 Mooncell 或 PRTS 的 MediaWiki 登录状态、用户名与用户页。"""
        chosen = site or ctx.default_site or "mooncell"
        try:
            s = resolve_site_key(chosen)
        except KeyError as e:
            raise ModelRetry(str(e)) from e
        return _dump(await get_client(s).whoami())

    @agent.tool_plain
    async def mw_quick_search(query: str, site: str | None = None) -> str:
        """在 Mooncell / PRTS 快速搜索页面标题与链接（重活请派单给 Worker）。"""
        chosen = site or ctx.default_site or "mooncell"
        try:
            s = resolve_site_key(chosen)
        except KeyError as e:
            raise ModelRetry(str(e)) from e
        client = get_client(s)
        hits = await client.search(query, limit=6)
        return _dump(
            [
                {
                    "title": h.title,
                    "url": client.config.page_url(h.title),
                    "snippet": h.snippet,
                }
                for h in hits
            ]
        )

    @agent.tool_plain
    async def query_fgo_server_status(region: str = "jp") -> str:
        """查询 FGO 国服(cn) 或 日服(jp) 当前服务器与维护状态。"""
        try:
            return await fgo_status.fetch_status(region)
        except Exception as e:
            return f"查询 FGO 服务器状态失败：{e}"

    @agent.tool_plain
    async def lookup_abbr(text: str) -> str:
        """查询网络拼音首字母缩写含义（原能不能好好说话 /hhsh 功能）。"""
        try:
            return await nbnhhsh.guess_abbr(text)
        except Exception as e:
            return f"查询缩写失败：{e}"

    @agent.tool_plain
    async def torappu_query(
        action: str,
        keyword: str = "",
        version: str | None = None,
    ) -> str:
        """查询 PRTS Torappu 明日方舟解包资源站数据（原 /torappu* 与 /材料需求 功能）。

        Args:
            action: 可选 ``health``（服务状态）、``versions``（版本列表）、
                ``version_detail``（版本详情）、``search``（搜资源清单）、
                ``detail``（查资源所属 bundle）、``dir``（浏览清单目录）、
                ``files``（搜解包文件或以 / 结尾列目录）、
                ``bundle``（查 bundle 记录）、``item_demand``（查材料需求统计）。
            keyword: 关键词、资源路径、目录路径、bundle 名/ID 或材料名。
            version: 可选版本 ID 或 res 版本号，缺省用最新版。
        """
        act = action.strip().lower()
        try:
            match act:
                case "health":
                    return _dump(await torappu.get_health())
                case "versions":
                    versions = await torappu.list_versions()
                    return _dump(versions[-10:])
                case "version_detail":
                    ver = await torappu.resolve_version(version or keyword or None)
                    return _dump(await torappu.get_version_detail(int(ver["id"])))
                case "search":
                    ver = await torappu.resolve_version(version)
                    rows = await torappu.search_manifest(int(ver["id"]), keyword)
                    return _dump({"version": ver["resVersion"], "items": rows[:25]})
                case "detail":
                    ver = await torappu.resolve_version(version)
                    return _dump(
                        await torappu.get_manifest_detail(int(ver["id"]), keyword)
                    )
                case "dir":
                    ver = await torappu.resolve_version(version)
                    return _dump(
                        await torappu.list_manifest_children(
                            int(ver["id"]), keyword or None
                        )
                    )
                case "files":
                    if keyword.endswith("/"):
                        return _dump(await torappu.list_files(keyword))
                    return _dump((await torappu.search_files(keyword))[:30])
                case "bundle":
                    if keyword.isdigit():
                        return _dump(await torappu.get_bundle(int(keyword)))
                    vid = (
                        int((await torappu.resolve_version(version))["id"])
                        if version
                        else None
                    )
                    return _dump(
                        (
                            await torappu.filter_bundles(
                                path=keyword or None, version_id=vid
                            )
                        )[:25]
                    )
                case "item_demand":
                    return _dump(await torappu.get_item_demand(keyword))
                case _:
                    raise ModelRetry(
                        "action 必须是 health / versions / version_detail / search / "
                        "detail / dir / files / bundle / item_demand 之一"
                    )
        except Exception as e:
            return f"Torappu 查询失败：{e}"

    @agent.tool_plain
    async def torappu_relaunch(
        version: str | None = None,
        prev_version: str | None = None,
        include: str | None = None,
        exclude: str | None = None,
    ) -> str:
        """发起 Torappu 资源解包容器重跑（仅限 Bot 全局超管，代码层硬鉴权）。"""
        if not permissions.is_superuser(ctx.user_id):
            return "权限不足：发起 Torappu 重跑仅限超级用户操作。"
        if not torappu.torappu_config.torappu_auth_token:
            return "未配置 TORAPPU_AUTH_TOKEN，无法发起重跑。"
        versions = await torappu.list_versions()
        if len(versions) < 2:
            return "Torappu 版本数量不足，无法确定对比基线版本。"
        target_idx = (
            torappu.find_version(versions, version) if version else len(versions) - 1
        )
        if target_idx is None:
            return f"未找到目标版本：{version}"
        prev_idx = (
            torappu.find_version(versions, prev_version)
            if prev_version
            else target_idx - 1
        )
        if prev_idx is None or prev_idx < 0:
            return f"未找到上一版本：{prev_version}"
        target = versions[target_idx]
        prev = versions[prev_idx]
        res = await torappu.launch_container(
            target["clientVersion"],
            target["resVersion"],
            prev["clientVersion"],
            prev["resVersion"],
            include or None,
            exclude or None,
        )
        logger.info(
            f"超管 {ctx.user_id} 通过 chat 发起 Torappu 重跑："
            f"{prev['resVersion']} -> {target['resVersion']}"
        )
        return _dump(res)

    @agent.tool_plain
    async def fgo_quick_search(
        query: str, kind: str = "servant", region: str | None = None
    ) -> str:
        """快速搜索 FGO 从者 / 礼装 / 活动 / 道具的基础索引（Atlas Academy）。"""
        reg = fgo_data.normalize_region(region)
        provider = fgo_data.get_fgo_provider()
        k = kind.strip().lower()
        try:
            if k in {"servant", "从者"}:
                rows = await provider.search_servants(query, region=reg, limit=8)
            elif k in {"ce", "equip", "礼装"}:
                rows = await provider.search_craft_essences(query, region=reg, limit=8)
            elif k in {"event", "活动"}:
                rows = await provider.search_events(query, region=reg, limit=8)
            elif k in {"item", "素材", "道具"}:
                rows = await provider.search_items(query, region=reg, limit=8)
            else:
                raise ModelRetry("kind 仅支持 servant / ce / event / item")
        except Exception as e:
            return f"FGO 数据查询失败：{e}"
        return _dump({"region": reg, "kind": k, "results": rows})
