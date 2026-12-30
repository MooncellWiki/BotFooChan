"""小红书链接卡片适配器：解析 ``xhslink.com`` 短链及页面内嵌的初始状态。"""

import asyncio
import re
import string

from curl_cffi.requests.exceptions import RequestException as CurlRequestError
import httpx
from nonebot import logger

from src.plugins.zssm.linkcard.models import (
    MAX_COUNT,
    MAX_HTML_BYTES,
    Block,
    Count,
    Icon,
    LinkCardError,
    Media,
    Post,
    as_count,
    as_dict,
    as_list,
    as_text,
    cn_count,
    cn_minute,
    decode_html,
    epoch,
    read_capped,
)
from src.plugins.zssm.linkcard.ssrf import impersonated_stream

from .common import main_request, parse_json

HOSTS = ("www.xiaohongshu.com", "xiaohongshu.com", "www.rednote.com", "rednote.com")
SHORT_LINK_HOSTS = ("xhslink.com", "xhslink.cn")
_NOTE_PATH_RE = re.compile(r"^/(?:discovery/item|explore)/([0-9a-f]{24})/?$")
_SHORT_PATH_RE = re.compile(r"^/(?:[a-z]/)?[0-9A-Za-z]{1,32}/?$")
_ACCEPT_LANGUAGE = "zh-CN,zh;q=0.9,en;q=0.8"
_STATE_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*(?=\{)")
_JS_TOKEN_RE = re.compile(
    r'"(?:[^"\\]+|\\[\s\S]?)*"?|'
    r"new\s+Set\(\s*\)|"
    r"new\s+[A-Z][A-Za-z]{0,20}\(|"
    r"[A-Za-z_$][\w$]*|[{\[]|[}\]]|[^\"{}\[\]A-Za-z_$]+"
)
_WORD_START = frozenset(string.ascii_letters + "_$")
_TOPIC_RE = re.compile(r"#([^#\[\]\n]{1,64})\[[^#\[\]\n]{1,8}\]#")
_COUNT_RE = re.compile(r"\d[\d,.]{0,12}[万亿wWkK]?\+?")
_MAX_REFUSAL_CHARS = 100
_REFUSAL_HINT = (
    "可能是笔记已删除、设为私密或受限，也可能是链接里没有分享令牌（xsec_token）："
    "只有从小红书 App 的分享按钮复制的完整链接，未登录的访客才能打开"
)


async def short_link(client: httpx.AsyncClient, url: httpx.URL) -> str | None:
    """展开 ``xhslink.com`` 短链，保留查询参数中的 ``xsec_token``。"""
    if not _SHORT_PATH_RE.match(url.path):
        return None
    resp = await main_request(
        client,
        "GET",
        url,
        "xiaohongshu short link",
        max_bytes=64 * 1024,
        follow_redirects=False,
    )
    if (
        resp is None
        or not resp.is_redirect
        or not (location := resp.headers.get("location"))
    ):
        return None
    return str(resp.url.join(location))


def short_link_key(url: httpx.URL) -> str | None:
    return f"{url.host}{url.path}" if _SHORT_PATH_RE.match(url.path) else None


def card_key(url: httpx.URL) -> str | None:
    match = _NOTE_PATH_RE.match(url.path)
    return f"xiaohongshu:{match.group(1)}" if match is not None else None


async def card(
    _client: httpx.AsyncClient,
    url: httpx.URL,
    *,
    proxy: str | None = None,
) -> Post | None:
    match = _NOTE_PATH_RE.match(url.path)
    if match is None:
        return None
    found = await _note(url, match.group(1), proxy=proxy)
    if found is None:
        return None
    # 记录规范化链接，避免把个人分享令牌 xsec_token 写入会话历史或模型日志
    link = f"https://www.xiaohongshu.com/explore/{match.group(1)}"
    return _card_post(found, link)


def _card_post(found: dict, link: str) -> Post:
    user, interact = as_dict(found.get("user")), as_dict(found.get("interactInfo"))
    place = as_text(found.get("ipLocation")).strip()
    when = epoch(found.get("time"), ms=True)
    pictures = _images(found)
    if found.get("type") == "video":
        capa = as_dict(as_dict(found.get("video")).get("capa"))
        seconds = _seconds(capa.get("duration"))
        media = [
            Media("video", pictures[0] if pictures else "", duration_s=seconds or None)
        ]
    else:
        media = [Media("photo", picture) for picture in pictures]
    counts: tuple[tuple[Icon, str, str], ...] = (
        ("likes", "赞", "likedCount"),
        ("favorites", "收藏", "collectedCount"),
        ("replies", "评论", "commentCount"),
        ("shares", "分享", "shareCount"),
    )
    return Post(
        site="xiaohongshu",
        url=link,
        author=as_text(user.get("nickname")).strip() or "小红书用户",
        avatar=as_text(user.get("avatar")),
        when=cn_minute(when) if when else "",
        facts=[f"IP 属地 {place}"] if place else [],
        blocks=[
            Block("title", as_text(found.get("title"))),
            Block("text", clean_desc(found.get("desc"))),
        ],
        media=media,
        counts=[
            Count(icon, label, shown)
            for icon, label, key in counts
            if (shown := _count(interact.get(key)))
        ],
    )


async def _note(
    url: httpx.URL, note_id: str, *, proxy: str | None = None
) -> dict | None:
    page = await _page(url, proxy=proxy)
    if page is None:
        return None
    final, html = page
    if refusal := _refusal_page(final):
        raise LinkCardError(f"小红书说「{refusal}」：{_REFUSAL_HINT}")
    if html is None:
        return None
    state = await asyncio.to_thread(page_state, html)
    found = note_in_state(state, note_id)
    if found is None and (refusal := refusal_in_state(state)):
        raise LinkCardError(f"小红书说「{refusal}」：{_REFUSAL_HINT}")
    return found


async def _page(
    url: httpx.URL, *, proxy: str | None = None
) -> tuple[httpx.URL, str | None] | None:
    try:
        async with impersonated_stream(
            str(url),
            headers={"Accept-Language": _ACCEPT_LANGUAGE},
            proxy=proxy,
        ) as resp:
            final, charset = httpx.URL(resp.url), resp.charset
            if resp.status_code != 200:
                return final, None
            data, capped = await read_capped(resp.chunks, MAX_HTML_BYTES)
    except (CurlRequestError, LinkCardError) as exc:
        logger.warning(f"xiaohongshu note failed: {exc!r}")
        return None
    return final, None if capped else decode_html(data, charset)


def page_state(html: str) -> object:
    """提取页面里的 ``window.__INITIAL_STATE__``。"""
    match = _STATE_RE.search(html)
    return js_object(html, match.end()) if match is not None else None


def note_in_state(state: object, note_id: str) -> dict | None:
    detail = as_dict(
        as_dict(as_dict(as_dict(state).get("note")).get("noteDetailMap")).get(note_id)
    )
    found = as_dict(detail.get("note"))
    has_content = (
        as_text(found.get("title")).strip()
        or as_text(found.get("desc")).strip()
        or _images(found)
    )
    return found if has_content else None


def refusal_in_state(state: object) -> str | None:
    info = as_dict(as_dict(as_dict(state).get("note")).get("serverRequestInfo"))
    if info.get("state") != "fail":
        return None
    raw = as_text(info.get("errMsg")).strip()
    error = parse_json(raw)
    if isinstance(error, dict):
        message = as_text(as_dict(error.get("data")).get("msg")) or as_text(
            error.get("msg")
        )
    else:
        message = raw
    return message.strip()[:_MAX_REFUSAL_CHARS] or None


def _refusal_page(final: httpx.URL) -> str | None:
    if not final.path.startswith("/404"):
        return None
    if message := final.params.get("error_msg", "").strip()[:_MAX_REFUSAL_CHARS]:
        return message
    code = final.params.get("errorCode") or final.params.get("error_code") or ""
    return (
        f"你访问的页面不见了（错误码 {code}）"
        if re.fullmatch(r"-?\d{1,12}", code)
        else None
    )


def js_object(source: str, start: int) -> object:
    """将 JS 对象字面量（含裸 ``undefined`` 与 ``new Set([...])``）转为 Python 数据。"""
    parts: list[str] = []
    depth = 0
    for match in _JS_TOKEN_RE.finditer(source, start):
        token = match.group()
        head = token[0]
        if head in "{[":
            depth += 1
        elif head in "}]":
            depth -= 1
        elif head == '"':
            pass
        elif token == "undefined":
            token = "null"
        elif token.startswith("new") and token.endswith(")"):
            token = "[]"
        elif token.startswith("new"):
            token = ""
        elif head not in _WORD_START:
            token = token.replace(")", "")
        parts.append(token)
        if depth <= 0:
            break
    return parse_json("".join(parts))


def clean_desc(value: object) -> str:
    """将 ``#话题[话题]#`` 转成普通 ``#话题`` 并折叠多余空行。"""
    text = _TOPIC_RE.sub(r"#\1", as_text(value))
    text = "\n".join(line.strip() for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _images(found: dict) -> list[str]:
    urls: list[str] = []
    for image in as_list(found.get("imageList")):
        image = as_dict(image)
        scenes = {
            as_text(i.get("imageScene")): as_text(i.get("url"))
            for i in as_list(image.get("infoList"))
            if as_dict(i)
        }
        url = (
            as_text(image.get("urlDefault"))
            or scenes.get("WB_DFT")
            or as_text(image.get("urlPre"))
        )
        if url.startswith("http://"):
            url = f"https://{url.removeprefix('http://')}"
        if url.startswith("https://") and len(url) <= 2048:
            urls.append(url)
    return urls


def _count(value: object) -> str:
    if (count := as_count(value)) is not None:
        return cn_count(count)
    return value if isinstance(value, str) and _COUNT_RE.fullmatch(value) else ""


def _seconds(value: object) -> int:
    if isinstance(value, float) and 0 < value < MAX_COUNT:
        return round(value)
    return as_count(value) or 0
