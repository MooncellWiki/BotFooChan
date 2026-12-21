"""基于 httpx 的 MediaWiki 1.43 异步客户端与多站点注册表。

设计约束：
- 读接口（search / get_page / revisions / parse 等）不要求登录即可工作；
- 写接口（edit_page / save_sandbox）自动走 BotPassword 登录 + CSRF token 缓存，
  支持 ``badtoken`` 一次自动刷新重试，并强制检查命名空间白名单、``maxlag`` 与
  站点内写间隔限流；
- 凭据仅存在于本模块内部，绝不拼入日志、错误信息或模型上下文。
"""

import asyncio
from html import unescape
import re
import time
from typing import Any

from bs4 import BeautifulSoup
import httpx
from nonebot import logger

from src.providers.settings import on_change

from .config import SiteConfig, mw_config
from .models import (
    EditConflictError,
    EditResult,
    MediaWikiError,
    NamespaceDeniedError,
    PageContent,
    ParseCheckResult,
    RecentChangeEntry,
    RevisionEntry,
    SearchHit,
)

_HTML_TAG = re.compile(r"<[^>]+>")

READ_ONLY_ACTIONS = frozenset(
    {
        "query",
        "parse",
        "expandtemplates",
        "compare",
        "ask",
        "askargs",
        "browsebysubject",
        "opensearch",
        "paraminfo",
        "sitematrix",
    }
)
"""允许通过受控只读代理执行的 MediaWiki action 白名单（绝不包含任何写或登录接口）。"""


def _strip_html(text: str) -> str:
    return unescape(_HTML_TAG.sub("", text)).strip()


class MediaWikiClient:
    """单个 MediaWiki 站点的异步客户端（维护独立 CookieJar 与写锁）。"""

    def __init__(self, site_key: str, site_config: SiteConfig) -> None:
        self.site_key = site_key
        self.config = site_config
        self._http = httpx.AsyncClient(
            timeout=mw_config.timeout,
            headers={"User-Agent": mw_config.user_agent},
            follow_redirects=True,
            proxy=mw_config.proxy,
        )
        self._auth_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._logged_in = False
        self._bot_username: str | None = None
        self._csrf_token: str | None = None
        self._last_edit_monotonic = 0.0

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        data: dict[str, Any] | None = None,
        with_maxlag: bool = False,
    ) -> dict[str, Any]:
        query = {"format": "json", "formatversion": "2", **params}
        if with_maxlag and self.config.maxlag > 0:
            query["maxlag"] = str(self.config.maxlag)
        body = {"format": "json", "formatversion": "2", **data} if data else None
        if body is not None and with_maxlag and self.config.maxlag > 0:
            body["maxlag"] = str(self.config.maxlag)

        if method == "GET":
            resp = await self._http.get(self.config.api_url, params=query)
        else:
            resp = await self._http.post(
                self.config.api_url,
                params=query if body is None else None,
                data=body if body is not None else query,
            )
        resp.raise_for_status()
        payload: dict[str, Any] = resp.json()
        if "error" in payload:
            err = payload["error"]
            code = str(err.get("code", "unknown"))
            info = str(err.get("info", ""))
            if code == "editconflict":
                raise EditConflictError(self.site_key, code, info)
            raise MediaWikiError(self.site_key, code, info)
        return payload

    async def _ensure_logged_in(self, *, force: bool = False) -> None:
        if not self.config.has_credentials:
            raise MediaWikiError(
                self.site_key,
                "no_credentials",
                f"站点 {self.config.name} 尚未配置 BotPassword 用户名或密码",
            )
        async with self._auth_lock:
            if self._logged_in and not force:
                return
            token_resp = await self._request(
                "GET",
                {"action": "query", "meta": "tokens", "type": "login"},
            )
            login_token = token_resp["query"]["tokens"]["logintoken"]
            login_resp = await self._request(
                "POST",
                {},
                data={
                    "action": "login",
                    "lgname": self.config.username,
                    "lgpassword": self.config.password,
                    "lgtoken": login_token,
                },
            )
            login = login_resp.get("login", {})
            if login.get("result") != "Success":
                reason = str(login.get("reason") or login.get("result") or "unknown")
                raise MediaWikiError(self.site_key, "login_failed", reason)
            self._logged_in = True
            self._bot_username = str(login.get("lgusername", "")) or None
            self._csrf_token = None
            logger.info(
                f"MediaWiki [{self.site_key}] 登录成功：{self._bot_username or ''}"
            )

    async def _maybe_login(self) -> None:
        """若配置了凭据且尚未登录，在只读查询前先登录以获得机器人身份与限额。"""
        if not self.config.has_credentials or self._logged_in:
            return
        try:
            await self._ensure_logged_in()
        except Exception as e:
            logger.warning(
                f"MediaWiki [{self.site_key}] 自动登录失败，降级为匿名只读：{e}"
            )

    async def whoami(self) -> dict[str, Any]:
        """检查并验证本客户端在目标 Wiki 的登录状态与用户名（绝不返回凭据）。"""
        login_error: str | None = None
        if self.config.has_credentials:
            try:
                await self._ensure_logged_in()
            except MediaWikiError as e:
                login_error = str(e)
        data = await self._request(
            "GET",
            {"action": "query", "meta": "userinfo", "uiprop": "groups"},
        )
        ui = data.get("query", {}).get("userinfo", {})
        user_id = int(ui.get("id", 0))
        is_anon = bool(ui.get("anon", False)) or user_id == 0
        username = "" if is_anon else str(ui.get("name", ""))
        if not is_anon and username:
            self._logged_in = True
            self._bot_username = username
        return {
            "site": self.site_key,
            "site_name": self.config.name,
            "has_credentials": self.config.has_credentials,
            "logged_in": not is_anon,
            "user_id": user_id,
            "username": username,
            "user_page": f"User:{username}" if username else "",
            "groups": list(ui.get("groups", [])),
            "sandbox_prefix": self.config.sandbox_prefix,
            "editable_namespaces": list(self.config.editable_namespaces),
            "protected_namespaces": list(self.config.protected_namespaces),
            **({"login_error": login_error} if login_error else {}),
        }

    async def _get_csrf_token(self, *, refresh: bool = False) -> str:
        await self._ensure_logged_in(force=refresh)
        async with self._auth_lock:
            if self._csrf_token and not refresh:
                return self._csrf_token
            resp = await self._request(
                "GET",
                {"action": "query", "meta": "tokens", "type": "csrf"},
            )
            token = str(resp["query"]["tokens"]["csrftoken"])
            if not token or token == "+\\":
                # 会话可能失效，强制重登一次
                self._logged_in = False
                raise MediaWikiError(
                    self.site_key, "assertuserfailed", "CSRF token 为匿名令牌"
                )
            self._csrf_token = token
            return token

    async def _throttle_write(self) -> None:
        interval = self.config.min_edit_interval
        if interval <= 0:
            return
        elapsed = time.monotonic() - self._last_edit_monotonic
        if elapsed < interval:
            await asyncio.sleep(interval - elapsed)

    # ---------- 只读查询 ----------

    async def search(
        self,
        query: str,
        *,
        namespace: int | None = None,
        limit: int = 10,
    ) -> list[SearchHit]:
        await self._maybe_login()
        params: dict[str, Any] = {
            "action": "query",
            "list": "search",
            "srsearch": query,
            "srlimit": str(max(1, min(limit, 30))),
        }
        if namespace is not None:
            params["srnamespace"] = str(namespace)
        data = await self._request("GET", params)
        rows = data.get("query", {}).get("search", [])
        return [
            SearchHit(
                title=str(item.get("title", "")),
                page_id=int(item.get("pageid", 0)),
                snippet=_strip_html(str(item.get("snippet", ""))),
                size=int(item.get("size", 0)),
                timestamp=str(item.get("timestamp", "")),
            )
            for item in rows
        ]

    async def get_page(self, title: str) -> PageContent:
        await self._maybe_login()
        data = await self._request(
            "GET",
            {
                "action": "query",
                "titles": title,
                "prop": "revisions|info",
                "rvprop": "ids|timestamp|content|contentmodel",
                "rvslots": "main",
                "redirects": "1",
            },
        )
        pages = data.get("query", {}).get("pages", [])
        if not pages:
            return PageContent(
                site=self.site_key,
                title=title,
                page_id=None,
                namespace=0,
                exists=False,
                content="",
                rev_id=None,
                timestamp=None,
                content_model="wikitext",
                url=self.config.page_url(title),
            )
        page = pages[0]
        resolved_title = str(page.get("title", title))
        ns = int(page.get("ns", 0))
        if page.get("missing") or "revisions" not in page:
            return PageContent(
                site=self.site_key,
                title=resolved_title,
                page_id=None,
                namespace=ns,
                exists=False,
                content="",
                rev_id=None,
                timestamp=None,
                content_model=str(page.get("contentmodel", "wikitext")),
                url=self.config.page_url(resolved_title),
            )
        rev = page["revisions"][0]
        main_slot = rev.get("slots", {}).get("main", {})
        return PageContent(
            site=self.site_key,
            title=resolved_title,
            page_id=int(page["pageid"]) if "pageid" in page else None,
            namespace=ns,
            exists=True,
            content=str(main_slot.get("content", "")),
            rev_id=int(rev["revid"]) if "revid" in rev else None,
            timestamp=str(rev.get("timestamp", "")) or None,
            content_model=str(main_slot.get("contentmodel", "wikitext")),
            url=self.config.page_url(resolved_title),
        )

    async def get_revisions(
        self, title: str, *, limit: int = 10
    ) -> list[RevisionEntry]:
        await self._maybe_login()
        data = await self._request(
            "GET",
            {
                "action": "query",
                "titles": title,
                "prop": "revisions",
                "rvprop": "ids|timestamp|user|size|comment",
                "rvlimit": str(max(1, min(limit, 30))),
                "redirects": "1",
            },
        )
        pages = data.get("query", {}).get("pages", [])
        if not pages or pages[0].get("missing"):
            return []
        return [
            RevisionEntry(
                rev_id=int(rev.get("revid", 0)),
                parent_id=int(rev.get("parentid", 0)),
                user=str(rev.get("user", "")),
                timestamp=str(rev.get("timestamp", "")),
                size=int(rev.get("size", 0)),
                comment=str(rev.get("comment", "")),
            )
            for rev in pages[0].get("revisions", [])
        ]

    async def what_links_here(
        self,
        title: str,
        *,
        transclusions_only: bool = False,
        namespace: int | None = None,
        limit: int = 30,
    ) -> list[str]:
        await self._maybe_login()
        capped = str(max(1, min(limit, 50)))
        if transclusions_only:
            params: dict[str, Any] = {
                "action": "query",
                "list": "embeddedin",
                "eititle": title,
                "eilimit": capped,
            }
            if namespace is not None:
                params["einamespace"] = str(namespace)
            key = "embeddedin"
        else:
            params = {
                "action": "query",
                "list": "backlinks",
                "bltitle": title,
                "bllimit": capped,
            }
            if namespace is not None:
                params["blnamespace"] = str(namespace)
            key = "backlinks"
        data = await self._request("GET", params)
        return [str(row.get("title", "")) for row in data.get("query", {}).get(key, [])]

    async def recent_changes(
        self,
        *,
        limit: int = 20,
        namespace: int | None = None,
    ) -> list[RecentChangeEntry]:
        await self._maybe_login()
        params: dict[str, Any] = {
            "action": "query",
            "list": "recentchanges",
            "rcprop": "title|ids|timestamp|user|comment|flags|sizes",
            "rclimit": str(max(1, min(limit, 50))),
            "rctype": "edit|new",
        }
        if namespace is not None:
            params["rcnamespace"] = str(namespace)
        data = await self._request("GET", params)
        rows = data.get("query", {}).get("recentchanges", [])
        return [
            RecentChangeEntry(
                rc_id=int(r.get("rcid", 0)),
                rev_id=int(r.get("revid", 0)),
                old_rev_id=int(r.get("old_revid", 0)),
                title=str(r.get("title", "")),
                namespace=int(r.get("ns", 0)),
                user=str(r.get("user", "")),
                timestamp=str(r.get("timestamp", "")),
                comment=str(r.get("comment", "")),
                change_type=str(r.get("type", "edit")),
                minor=bool(r.get("minor", False)),
                bot=bool(r.get("bot", False)),
            )
            for r in rows
        ]

    async def category_members(self, category: str, *, limit: int = 50) -> list[str]:
        await self._maybe_login()
        cmtitle = (
            category
            if category.startswith(("Category:", "分类:"))
            else f"Category:{category}"
        )
        data = await self._request(
            "GET",
            {
                "action": "query",
                "list": "categorymembers",
                "cmtitle": cmtitle,
                "cmlimit": str(max(1, min(limit, 100))),
            },
        )
        return [
            str(item.get("title", ""))
            for item in data.get("query", {}).get("categorymembers", [])
        ]

    async def raw_read_api(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        method: str = "GET",
    ) -> dict[str, Any]:
        """受控只读 MediaWiki API 代理（白名单 action，自动复用机器人登录态）。

        供 Codex 沙箱内 ``wiki-mw api`` 使用：放行 ``query / parse / compare /
        expandtemplates / ask`` 等只读查询，同时硬性拒绝任何写接口与 token 探测。
        """
        act = action.strip().lower()
        if act not in READ_ONLY_ACTIONS:
            allowed = ", ".join(sorted(READ_ONLY_ACTIONS))
            raise MediaWikiError(
                self.site_key,
                "action_denied",
                f"只读代理拒绝 action={action!r}（仅允许：{allowed}）",
            )
        clean: dict[str, Any] = {}
        for k, v in (params or {}).items():
            key = str(k).strip()
            if not key or key.lower() in {"action", "format", "formatversion"}:
                continue
            if key.lower() == "intoken":
                raise MediaWikiError(
                    self.site_key, "param_denied", "只读代理禁止请求写令牌参数"
                )
            clean[key] = str(v)

        if act == "query":
            meta_items = {
                part.strip().lower()
                for part in str(clean.get("meta", "")).split("|")
                if part.strip()
            }
            if "tokens" in meta_items:
                raise MediaWikiError(
                    self.site_key,
                    "param_denied",
                    "只读代理禁止查询 meta=tokens",
                )

        await self._maybe_login()
        full_params = {"action": act, **clean}
        if method.strip().upper() == "POST":
            return await self._request("POST", {}, data=full_params)
        return await self._request("GET", full_params)

    # ---------- 零副作用 Wikitext 渲染与校验 ----------

    async def parse_wikitext(self, title: str, text: str) -> ParseCheckResult:
        """调用 ``action=parse`` 校验 Wikitext（不落盘），检测 Lua 报错与红链。"""
        await self._maybe_login()
        data = await self._request(
            "POST",
            {},
            data={
                "action": "parse",
                "title": title,
                "text": text,
                "contentmodel": "wikitext",
                "prop": "text|categories|templates|links|parsewarnings",
                "disablelimitreport": "1",
            },
        )
        parsed = data.get("parse", {})
        html = str(parsed.get("text", ""))
        warnings = [str(w) for w in parsed.get("parsewarnings", [])]

        # 从渲染 HTML 里提取 Scribunto / MediaWiki 解析错误
        lua_errors: list[str] = []
        if html:
            soup = BeautifulSoup(html, "lxml")
            for node in soup.select(".scribunto-error, span.error, strong.error"):
                msg = " ".join(node.get_text(" ", strip=True).split())
                if msg and msg not in lua_errors:
                    lua_errors.append(msg)

        missing_links = [
            str(link.get("title", ""))
            for link in parsed.get("links", [])
            if not link.get("exists", False)
        ]
        categories = [
            str(cat.get("category", "")) for cat in parsed.get("categories", [])
        ]
        templates = [str(tpl.get("title", "")) for tpl in parsed.get("templates", [])]

        return ParseCheckResult(
            ok=not lua_errors,
            title=str(parsed.get("title", title)),
            html_preview=html,
            warnings=warnings,
            lua_errors=lua_errors,
            missing_links=missing_links[:30],
            categories=categories[:30],
            templates=templates[:50],
        )

    async def resolve_namespace(self, title: str) -> tuple[str, int]:
        """用 MediaWiki 服务端归一化标题并获取真实命名空间 ID，避免手写前缀解析出错。"""
        data = await self._request(
            "GET",
            {"action": "query", "titles": title, "prop": "info"},
        )
        pages = data.get("query", {}).get("pages", [])
        if not pages:
            return title, 0
        page = pages[0]
        return str(page.get("title", title)), int(page.get("ns", 0))

    # ---------- 写操作（仅由审批执行层或受限沙盒工具调用） ----------

    def check_namespace_writable(
        self, namespace: int, *, allow_protected: bool = False
    ) -> None:
        if namespace in self.config.protected_namespaces and not allow_protected:
            raise NamespaceDeniedError(
                self.site_key,
                "protected_namespace",
                f"命名空间 {namespace} 属于受保护空间，仅超管可批准写入",
            )
        if (
            not allow_protected
            and self.config.editable_namespaces
            and namespace not in self.config.editable_namespaces
        ):
            raise NamespaceDeniedError(
                self.site_key,
                "namespace_denied",
                f"命名空间 {namespace} 不在允许编辑列表 "
                f"{self.config.editable_namespaces} 中",
            )

    async def edit_page(
        self,
        title: str,
        text: str,
        summary: str,
        *,
        base_rev_id: int | None = None,
        start_timestamp: str | None = None,
        create_only: bool = False,
        minor: bool = False,
        allow_protected: bool = False,
    ) -> EditResult:
        """执行 ``action=edit``，强制携带乐观锁（baserevid）与 ``assert=user``。"""
        normalized_title, ns = await self.resolve_namespace(title)
        self.check_namespace_writable(ns, allow_protected=allow_protected)

        async with self._write_lock:
            for attempt in range(2):
                token = await self._get_csrf_token(refresh=attempt > 0)
                await self._throttle_write()
                payload: dict[str, Any] = {
                    "action": "edit",
                    "title": normalized_title,
                    "text": text,
                    "summary": summary[:480],
                    "token": token,
                    "assert": "user",
                }
                if self.config.bot_flag:
                    payload["bot"] = "1"
                if minor:
                    payload["minor"] = "1"
                if create_only:
                    payload["createonly"] = "1"
                if base_rev_id is not None:
                    payload["baserevid"] = str(base_rev_id)
                if start_timestamp:
                    payload["starttimestamp"] = start_timestamp

                try:
                    resp = await self._request(
                        "POST", {}, data=payload, with_maxlag=True
                    )
                except MediaWikiError as e:
                    if attempt == 0 and e.code in {"badtoken", "assertuserfailed"}:
                        logger.warning(
                            f"MediaWiki [{self.site_key}] token 失效"
                            f" ({e.code})，重新登录重试"
                        )
                        self._csrf_token = None
                        self._logged_in = False
                        continue
                    raise
                self._last_edit_monotonic = time.monotonic()
                edit = resp.get("edit", {})
                result = str(edit.get("result", ""))
                if result != "Success":
                    raise MediaWikiError(
                        self.site_key,
                        "edit_failed",
                        str(edit),
                    )
                final_title = str(edit.get("title", normalized_title))
                return EditResult(
                    site=self.site_key,
                    title=final_title,
                    result=result,
                    page_id=int(edit["pageid"]) if "pageid" in edit else None,
                    old_rev_id=int(edit["oldrevid"]) if "oldrevid" in edit else None,
                    new_rev_id=int(edit["newrevid"]) if "newrevid" in edit else None,
                    timestamp=str(edit.get("newtimestamp", "")) or None,
                    url=self.config.page_url(final_title),
                    nochange=bool(edit.get("nochange", False)),
                )
            raise MediaWikiError(self.site_key, "edit_failed", "token 重试后仍失败")

    async def save_sandbox(self, slug: str, text: str, summary: str) -> EditResult:
        """把草稿写入受限的机器人沙盒页（``sandbox_prefix + slug``），防止越权。"""
        prefix = self.config.sandbox_prefix.strip()
        if not prefix:
            raise MediaWikiError(
                self.site_key, "sandbox_disabled", "该站点未配置沙盒页前缀"
            )
        clean_slug = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff/]+", "_", slug).strip("/")
        if not clean_slug or ".." in clean_slug:
            raise MediaWikiError(
                self.site_key, "invalid_sandbox_slug", f"非法沙盒标识：{slug!r}"
            )
        title = f"{prefix.rstrip('/')}/{clean_slug}"
        normalized, ns = await self.resolve_namespace(title)
        expected_prefix, expected_ns = await self.resolve_namespace(
            f"{prefix.rstrip('/')}/probe"
        )
        expected_root = expected_prefix.removesuffix("/probe")
        if ns != expected_ns or not normalized.startswith(f"{expected_root}/"):
            raise NamespaceDeniedError(
                self.site_key,
                "sandbox_escape",
                f"沙盒标题越界：{normalized}",
            )
        return await self.edit_page(
            normalized, text, summary, minor=True, allow_protected=False
        )


_clients: dict[str, MediaWikiClient] = {}


@on_change("mediawiki")
async def _reset_clients(_old: object, _new: object) -> None:
    clients = list(_clients.values())
    _clients.clear()
    for client in clients:
        try:
            await client.aclose()
        except Exception as e:
            logger.opt(exception=e).debug("关闭旧 MediaWiki 客户端失败")


def list_sites() -> dict[str, SiteConfig]:
    """返回所有已配置的 MediaWiki 站点。"""
    return dict(mw_config.sites)


def resolve_site_key(site: str) -> str:
    """把站点别名（如 fgo/fgo.wiki/mc、ak/prts.wiki）归一化到配置键。"""
    raw = site.strip().lower()
    if raw in mw_config.sites:
        return raw
    aliases = {
        "fgo": "mooncell",
        "fgo.wiki": "mooncell",
        "mc": "mooncell",
        "mooncell": "mooncell",
        "ak": "prts",
        "arknights": "prts",
        "prts": "prts",
        "prts.wiki": "prts",
        "明日方舟": "prts",
    }
    mapped = aliases.get(raw)
    if mapped and mapped in mw_config.sites:
        return mapped
    raise KeyError(f"未知的 Wiki 站点 {site!r}，可用站点：{', '.join(mw_config.sites)}")


def get_site_config(site: str) -> SiteConfig:
    key = resolve_site_key(site)
    return mw_config.sites[key]


def get_client(site: str) -> MediaWikiClient:
    key = resolve_site_key(site)
    if (client := _clients.get(key)) is None:
        client = MediaWikiClient(key, mw_config.sites[key])
        _clients[key] = client
    return client
