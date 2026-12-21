"""Wiki 执行子代理（Worker）的工具装配与 YAGNI 干活准则。

能力边界靠「装配里没有」保证，而不是靠提示词约束：
- 有：MediaWiki 只读查询 & ``action=parse`` 校验、Torappu（PRTS 解包）、Atlas Academy
  （FGO 解包）、网页/PDF 正文提取、Wiki L1/L2 规范查询、``submit_wiki_draft``（生成 Diff
  并自动校验）、``report_progress / report_blocked / report_ready``；
- 没有：直接向聊天平台发消息的工具、直接对主空间调用 ``action=edit`` 的工具、裸 Shell。
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import functools
import json
from typing import Any

import httpx
import nonebot
from nonebot import logger
from pydantic_ai import Agent, ModelRetry

from src.providers import web_fetch
from src.providers.gamedata import fgo_data, torappu
from src.providers.llm import ModelEndpoint, create_agent
from src.providers.mediawiki import MediaWikiError, get_client, resolve_site_key

from . import board, rules
from .config import runtime_config

WORKER_WORK_RULES = """\
你是专门负责 Mooncell (fgo.wiki) 与 PRTS Wiki (prts.wiki) 调研、核对与词条起草\
的执行子代理（Worker）。
你不直接与群友对话，只向票据提交结构化报告与编辑草稿，由上级代理（Super）和\
管理员审阅交付。

【干活准则——最小改动、证据优先、严禁脑补】：
1. 只做票据明确要求的那件事。不要顺手格式化无关段落、不要重排原有模板参数\
顺序、不要修改未涉及的条目。
2. 动笔改页面前，必须先用 mw_get_page 读取目标页最新源码，并优先查参考同类页面\
或 Template 文档确认模板参数名与写法。需要确认机器人自身登录态、Wiki 用户名、\
用户页或沙盒前缀时，必须调用 mw_whoami（不要用 read_webpage 请求 api.php）。
3. 涉及数值、技能倍率、突破/专精材料、活动配置时，优先用游戏解包工具（PRTS 用 \
torappu_*，Mooncell 用 fgo_*）核对，不要凭记忆编造。
4. 先看下面的【站点编辑规范索引】，凡命中触发条件的规则，用 wiki_read_rule \
读完正文后再下笔。
5. 需要修改或创建 Wiki 页面时，必须调用 submit_wiki_draft 提交完整新正文（系统\
会自动算 Unified Diff、跑 MediaWiki action=parse 校验并在配置允许时写沙盒）。
   - 如果 submit_wiki_draft 返回了 Lua 报错或严重解析警告，必须检查原因并重新\
调用 submit_wiki_draft 修复（同页面新草稿会自动替换旧草稿）。
6. 遇到真正缺信息且无法从 Wiki / 解包 / 网页查证的情况，不要硬编，立即调用 \
report_blocked 说明卡点和需要编辑拍板的问题。
7. 全部完成后，调用 report_ready 给出精简结论（做了什么、依据数据来源、改动\
要点与潜在风险；不要多余客套语，不要贴整篇源码）。
"""


def _dump(data: Any, *, limit: int = 12000) -> str:
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if len(text) > limit:
        return text[:limit] + "\n...[结果过长已截断]"
    return text


def _safe_tool[**P](
    fn: Callable[P, Awaitable[str]],
) -> Callable[P, Awaitable[str]]:
    """把外部网络/API/参数错误转成结构化错误返给模型，避免单次异常炸死整张工单。"""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> str:
        try:
            return await fn(*args, **kwargs)
        except ModelRetry:
            raise
        except (
            MediaWikiError,
            httpx.HTTPError,
            ValueError,
            LookupError,
            RuntimeError,
        ) as e:
            return _dump(
                {
                    "ok": False,
                    "error_type": type(e).__name__,
                    "error": str(e),
                }
            )

    return wrapper


@dataclass
class WorkerOutcome:
    """记录单轮 Worker 通过 report/draft 工具主动上报的显式状态。"""

    submitted_draft_ids: list[int] = field(default_factory=list)
    reported_ready: str | None = None
    reported_blocked_summary: str | None = None
    reported_blocked_question: str | None = None


def build_worker_agent(
    endpoint: ModelEndpoint,
    *,
    ticket_id: int,
    default_site: str | None,
    l1_rules_index: str,
    workspace_extra_instructions: str = "",
) -> tuple[Agent[None, str], WorkerOutcome]:
    """为单张票据装配隔离的 Wiki Worker Agent。"""
    outcome = WorkerOutcome()
    site_hint = (
        f"本票据默认站点：{default_site}（可在工具参数 site 中指定 mooncell 或 prts）。"
        if default_site
        else "站点未预先指定，请根据任务内容在工具参数 site 中指定 mooncell 或 prts。"
    )
    parts = [
        WORKER_WORK_RULES,
        f"当前票据号：#{ticket_id}\n{site_hint}",
        f"【站点编辑规范索引（L1，命中请调 wiki_read_rule 读正文）】\n{l1_rules_index}",
    ]
    if runtime_config.worker_extra_prompt.strip():
        parts.append(f"【全局补充规则】\n{runtime_config.worker_extra_prompt.strip()}")
    if workspace_extra_instructions.strip():
        parts.append(f"【本群工作区补充规则】\n{workspace_extra_instructions.strip()}")

    agent = create_agent(
        endpoint,
        instructions="\n\n".join(parts),
        retries=2,
        web_search=runtime_config.worker_web_search,
        task=f"wiki_worker#{ticket_id}",
    )

    def _site(site: str | None) -> str:
        chosen = (site or default_site or "").strip()
        if not chosen:
            raise ModelRetry("请明确指定 site 参数：mooncell 或 prts")
        try:
            return resolve_site_key(chosen)
        except KeyError as e:
            raise ModelRetry(str(e)) from e

    def _register_tool[**P](
        fn: Callable[P, Awaitable[str]],
    ) -> Callable[P, Awaitable[str]]:
        return agent.tool_plain(_safe_tool(fn))

    # ---------- 1. MediaWiki 只读与校验工具 ----------

    @_register_tool
    async def mw_whoami(site: str | None = None) -> str:
        """查看机器人在 Mooncell 或 PRTS 的登录状态、Wiki 用户名、用户页与沙盒前缀。"""
        s = _site(site)
        return _dump(await get_client(s).whoami())

    @_register_tool
    async def mw_search(
        query: str,
        site: str | None = None,
        namespace: int | None = None,
        limit: int = 10,
    ) -> str:
        """在 Mooncell (mooncell) 或 PRTS (prts) 上搜索页面。

        Args:
            query: 搜索关键词（支持 MediaWiki 搜索语法，如 intitle:、incategory:）。
            site: 站点标识（mooncell 或 prts），缺省使用票据默认站点。
            namespace: 可选命名空间 ID（0=主空间、10=模板、14=分类、828=模块）。
            limit: 返回条数（1~30）。
        """
        s = _site(site)
        hits = await get_client(s).search(query, namespace=namespace, limit=limit)
        if not hits:
            return f"[{s}] 未搜索到与 {query!r} 相关的页面。"
        return _dump(
            [
                {
                    "title": h.title,
                    "page_id": h.page_id,
                    "size": h.size,
                    "timestamp": h.timestamp,
                    "snippet": h.snippet,
                }
                for h in hits
            ]
        )

    @_register_tool
    async def mw_get_page(
        title: str,
        site: str | None = None,
        start_line: int = 1,
        max_lines: int = 400,
    ) -> str:
        """读取 Wiki 页面最新 Wikitext 源码、命名空间与基线版本号 rev_id。

        Args:
            title: 页面完整标题（含命名空间前缀，如 ``Template:干员资料``）。
            site: 站点标识（mooncell 或 prts）。
            start_line: 起始行号（从 1 开始），大页面可分段阅读。
            max_lines: 最多返回行数（上限 600）。
        """
        s = _site(site)
        page = await get_client(s).get_page(title)
        if not page.exists:
            return (
                f"[{s}] 页面 {page.title!r}（ns={page.namespace}）目前不存在，"
                f"链接：{page.url}"
            )
        lines = page.content.splitlines()
        begin = max(1, start_line) - 1
        end = min(len(lines), begin + max(1, min(max_lines, 600)))
        body = "\n".join(
            f"{idx + 1}: {line}"
            for idx, line in enumerate(lines[begin:end], start=begin)
        )
        header = (
            f"[{s}] {page.title} | ns={page.namespace} | rev_id={page.rev_id} | "
            f"timestamp={page.timestamp} | 总行数={len(lines)} | "
            f"展示第 {begin + 1}~{end} 行 | {page.url}\n"
        )
        return header + body

    @_register_tool
    async def mw_get_revisions(
        title: str, site: str | None = None, limit: int = 10
    ) -> str:
        """查看页面最近的编辑历史（修订号、编辑者、时间、编辑摘要）。"""
        s = _site(site)
        revs = await get_client(s).get_revisions(title, limit=limit)
        if not revs:
            return f"[{s}] 页面 {title!r} 没有修订历史或不存在。"
        return _dump(
            [
                {
                    "rev_id": r.rev_id,
                    "user": r.user,
                    "timestamp": r.timestamp,
                    "size": r.size,
                    "comment": r.comment,
                }
                for r in revs
            ]
        )

    @_register_tool
    async def mw_what_links_here(
        title: str,
        site: str | None = None,
        transclusions_only: bool = False,
        namespace: int | None = None,
        limit: int = 30,
    ) -> str:
        """查看哪些页面链入或嵌入引用了指定页面/模板。

        Args:
            title: 页面或模板标题（查模板引用请带 ``Template:``）。
            site: 站点标识。
            transclusions_only: 为 True 时仅查模板嵌入引用（embeddedin）。
            namespace: 可选命名空间过滤。
            limit: 返回条数上限。
        """
        s = _site(site)
        titles = await get_client(s).what_links_here(
            title,
            transclusions_only=transclusions_only,
            namespace=namespace,
            limit=limit,
        )
        return _dump(
            {"site": s, "target": title, "count": len(titles), "pages": titles}
        )

    @_register_tool
    async def mw_recent_changes(
        site: str | None = None, namespace: int | None = None, limit: int = 20
    ) -> str:
        """查看站点最近更改（RecentChanges），适合巡检近期编辑动态。"""
        s = _site(site)
        rows = await get_client(s).recent_changes(limit=limit, namespace=namespace)
        return _dump(
            [
                {
                    "title": r.title,
                    "ns": r.namespace,
                    "type": r.change_type,
                    "rev_id": r.rev_id,
                    "user": r.user,
                    "timestamp": r.timestamp,
                    "comment": r.comment,
                    "bot": r.bot,
                }
                for r in rows
            ]
        )

    @_register_tool
    async def mw_category_members(
        category: str, site: str | None = None, limit: int = 50
    ) -> str:
        """列出某个分类下的页面成员（可用于查找同类参考词条）。"""
        s = _site(site)
        members = await get_client(s).category_members(category, limit=limit)
        return _dump({"site": s, "category": category, "members": members})

    @_register_tool
    async def mw_parse_check(title: str, wikitext: str, site: str | None = None) -> str:
        """用 MediaWiki action=parse 试渲染 Wikitext（不落盘），检查模板与 Lua 报错。"""
        s = _site(site)
        res = await get_client(s).parse_wikitext(title, wikitext)
        return _dump(
            {
                "ok": res.ok,
                "title": res.title,
                "lua_errors": res.lua_errors,
                "warnings": res.warnings,
                "missing_links": res.missing_links,
                "categories": res.categories,
                "templates_count": len(res.templates),
            }
        )

    # ---------- 2. Wiki 规范库 L2 读取与候选建议 ----------

    @agent.tool_plain
    async def wiki_read_rule(slug: str, site: str | None = None) -> str:
        """按 slug 读取已激活的站点编辑规范正文（L2）。"""
        s = _site(site) if site else (default_site or "all")
        rule = await rules.get_rule(s, slug)
        if rule is None:
            return f"未找到已激活的规范 {s}/{slug}"
        return f"【{rule.site}/{rule.slug}】{rule.title}\n\n{rule.content}"

    # ---------- 3. PRTS Torappu 解包数据工具 ----------

    @_register_tool
    async def torappu_versions(limit: int = 10) -> str:
        """获取 PRTS Torappu 资源站最近的明日方舟解包版本列表（最新在后）。"""
        versions = await torappu.list_versions()
        return _dump(versions[-max(1, min(limit, 30)) :])

    @_register_tool
    async def torappu_search_manifest(keyword: str, version: str | None = None) -> str:
        """在 Torappu 指定版本（缺省最新）的资源清单中按关键词搜索资源。"""
        ver = await torappu.resolve_version(version)
        rows = await torappu.search_manifest(int(ver["id"]), keyword)
        return _dump({"version": ver["resVersion"], "matches": rows[:40]})

    @_register_tool
    async def torappu_files(keyword_or_dir: str) -> str:
        """搜索或列出 Torappu 解包文件（以 ``/`` 结尾表示列目录，否则为关键词搜索）。"""
        if keyword_or_dir.endswith("/"):
            return _dump(await torappu.list_files(keyword_or_dir))
        return _dump((await torappu.search_files(keyword_or_dir))[:50])

    @_register_tool
    async def torappu_item_demand(item_name: str) -> str:
        """查询明日方舟某个道具/材料的全干员消耗需求统计。"""
        return _dump(await torappu.get_item_demand(item_name))

    # ---------- 4. Mooncell FGO 解包工具（Atlas Academy，可无缝替换） ----------

    @_register_tool
    async def fgo_search_servants(
        query: str, region: str | None = None, limit: int = 10
    ) -> str:
        """搜索 FGO 从者（支持日文/中文/英文名、编号或 ID），返回基础索引。"""
        reg = fgo_data.normalize_region(region)
        rows = await fgo_data.get_fgo_provider().search_servants(
            query, region=reg, limit=limit
        )
        return _dump({"region": reg, "results": rows})

    @_register_tool
    async def fgo_get_servant(identifier: str, region: str | None = None) -> str:
        """读取 FGO 从者完整解包数据（白值、配卡、技能倍率、宝具、再临材料与特性）。"""
        reg = fgo_data.normalize_region(region)
        try:
            data = await fgo_data.get_fgo_provider().get_servant(identifier, region=reg)
        except LookupError as e:
            raise ModelRetry(str(e)) from e
        return _dump(data, limit=18000)

    @_register_tool
    async def fgo_search_craft_essences(
        query: str, region: str | None = None, limit: int = 10
    ) -> str:
        """搜索 FGO 概念礼装。"""
        reg = fgo_data.normalize_region(region)
        rows = await fgo_data.get_fgo_provider().search_craft_essences(
            query, region=reg, limit=limit
        )
        return _dump({"region": reg, "results": rows})

    @_register_tool
    async def fgo_get_craft_essence(identifier: str, region: str | None = None) -> str:
        """读取 FGO 概念礼装详细数值与效果。"""
        reg = fgo_data.normalize_region(region)
        try:
            data = await fgo_data.get_fgo_provider().get_craft_essence(
                identifier, region=reg
            )
        except LookupError as e:
            raise ModelRetry(str(e)) from e
        return _dump(data)

    @_register_tool
    async def fgo_search_events(
        query: str, region: str | None = None, limit: int = 10
    ) -> str:
        """搜索 FGO 活动列表与时间。"""
        reg = fgo_data.normalize_region(region)
        rows = await fgo_data.get_fgo_provider().search_events(
            query, region=reg, limit=limit
        )
        return _dump({"region": reg, "results": rows})

    @_register_tool
    async def fgo_get_quest(quest_id: int, region: str | None = None) -> str:
        """读取 FGO 指定关卡 ID 的敌方配置、羁绊/QP/奖励。"""
        reg = fgo_data.normalize_region(region)
        return _dump(await fgo_data.get_fgo_provider().get_quest(quest_id, region=reg))

    @_register_tool
    async def fgo_search_items(
        query: str, region: str | None = None, limit: int = 10
    ) -> str:
        """搜索 FGO 道具与素材名称、ID 及说明。"""
        reg = fgo_data.normalize_region(region)
        rows = await fgo_data.get_fgo_provider().search_items(
            query, region=reg, limit=limit
        )
        return _dump({"region": reg, "results": rows})

    @_register_tool
    async def fgo_server_status(region: str = "jp") -> str:
        """查询 FGO 国服(cn)或日服(jp)当前维护状态与维护公告。"""
        if nonebot.get_plugin("fgo_server_status") is None:
            return "FGO 服务器状态插件未加载。"
        from src.plugins.fgo_server_status.common import fetch_status

        result = await fetch_status(region)
        if result is None:
            raise ModelRetry("服务器类型仅支持 国服(cn) 或 日服(jp)")
        return result

    # ---------- 5. 网页与 PDF 正文读取 ----------

    @_register_tool
    async def read_webpage(url: str, use_browser: bool = False) -> str:
        """读取官网公告/文档/网页纯文本正文；遇到 SPA 空页面可传 use_browser=True。"""
        return await web_fetch.fetch_webpage(url, use_browser=use_browser)

    @_register_tool
    async def read_pdf(url: str) -> str:
        """下载并提取 PDF 链接的文本内容。"""
        return await web_fetch.fetch_pdf(url)

    # ---------- 6. 票据草稿提交与结构化回报（Worker 唯一输出出口） ----------

    @agent.tool_plain
    async def submit_wiki_draft(
        page_title: str,
        proposed_wikitext: str,
        edit_summary: str,
        site: str | None = None,
        save_sandbox: bool | None = None,
    ) -> str:
        """提交一份 Wiki 页面修改草稿供管理员审批（绝不直接写主空间）。

        系统会自动读取页面当前基线 rev_id、计算 Unified Diff、调用 MediaWiki
        ``action=parse`` 检验 Lua 与模板错误，并在允许时写入机器人沙盒页。

        Args:
            page_title: 目标 Wiki 页面完整标题。
            proposed_wikitext: 修改后的完整页面 Wikitext 正文（不是 diff 片段）。
            edit_summary: 简明编辑摘要（将写入 MediaWiki 修订说明）。
            site: 站点（mooncell 或 prts），缺省用票据默认站点。
            save_sandbox: 可选，是否同步写入机器人沙盒页预览。
        """
        s = _site(site)
        if not proposed_wikitext.strip():
            raise ModelRetry("proposed_wikitext 不能为空")
        try:
            draft = await board.create_draft(
                ticket_id,
                site=s,
                page_title=page_title,
                proposed_text=proposed_wikitext,
                edit_summary=edit_summary,
                save_to_sandbox=save_sandbox,
            )
        except MediaWikiError as e:
            raise ModelRetry(f"提交草稿校验失败：{e}") from e

        outcome.submitted_draft_ids.append(draft.id)
        logger.info(
            f"Worker 提交草稿 #{draft.id}（票据 #{ticket_id}）："
            f"[{s}] {draft.page_title} "
            f"+{draft.added_lines}/-{draft.removed_lines} parse_ok={draft.parse_ok}"
        )
        return _dump(
            {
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
                    "parse 校验存在错误，请务必修复后重新提交 submit_wiki_draft！"
                    if not draft.parse_ok
                    else "草稿已落库等待管理员审批，请调用 report_ready 结束本轮。"
                ),
            }
        )

    @agent.tool_plain
    async def report_progress(summary: str) -> str:
        """记录一条中间阶段进展（供 Super peek 或后台查看，不会打扰群聊）。"""
        await board.add_report(
            ticket_id, kind="progress", summary=summary, actor="worker"
        )
        return "已记录进展。"

    @agent.tool_plain
    async def report_blocked(summary: str, question: str) -> str:
        """遇到缺失信息或需要人类编辑拍板时调用，将票据置为等人回答并通知上级。

        Args:
            summary: 目前已完成的工作与卡住原因。
            question: 明确要让人类编辑回答或拍板的具体问题。
        """
        await board.add_report(
            ticket_id,
            kind="blocked",
            summary=summary,
            question=question,
            actor="worker",
            outcome="blocked",
            mark_undelivered=True,
        )
        outcome.reported_blocked_summary = summary
        outcome.reported_blocked_question = question
        return "已上报卡点，请停止继续猜测并简要结束本轮。"

    @agent.tool_plain
    async def report_ready(summary: str) -> str:
        """任务完成时提交最终精简报告（调研结论或草稿改动说明）。"""
        await board.add_report(
            ticket_id,
            kind="ready",
            summary=summary,
            actor="worker",
            outcome="waiting_approval" if outcome.submitted_draft_ids else "ready",
            mark_undelivered=True,
        )
        outcome.reported_ready = summary
        return "已提交最终报告。"

    return agent, outcome
