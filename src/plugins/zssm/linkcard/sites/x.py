"""X（Twitter）帖子抓取与格式化。

优先走免 Key 的 FxTwitter 接口（``/2/thread/{id}``，可一次拿全主帖、上文串贴、引用帖、
X Article、投票、社区笔记与媒体）；仅当 FxTwitter 不可用且配置 ``zssm_x_bearer_token``
时回退到官方 X API v2。同时供 ``zssm`` 解释 X 链接与链接卡片共用。
"""

from collections import OrderedDict
from collections.abc import Mapping
from datetime import datetime
import re
import time
from typing import Any

import httpx
from nonebot import logger

from src.plugins.zssm.linkcard.models import (
    Block,
    Count,
    Icon,
    LinkCardError,
    Media,
    Post,
    PostGone,
    as_count,
    as_dict,
    as_list,
    as_text,
    cn_count,
    cn_minute,
    epoch,
    media_label,
)
from src.plugins.zssm.linkcard.ssrf import bounded_request, guarded_client

from .common import MAX_JSON_BYTES, parse_json

FX_API = "https://api.fxtwitter.com"
X_API = "https://api.x.com"
# FxTwitter 位于 Cloudflare 后，默认 httpx UA 会吃质询，自报 Bot 名称可正常放行
USER_AGENT = "botfoochan/1.0 (+https://github.com/MooncellWiki/BotFooChan)"
HOSTS = frozenset(
    {
        "x.com",
        "www.x.com",
        "mobile.x.com",
        "twitter.com",
        "www.twitter.com",
        "mobile.twitter.com",
        "fxtwitter.com",
        "www.fxtwitter.com",
        "fixupx.com",
        "www.fixupx.com",
        "vxtwitter.com",
        "www.vxtwitter.com",
        "fixvx.com",
    }
)
_STATUS_RE = re.compile(
    r"^/(?:i/web|[A-Za-z0-9_]{1,15})/status(?:es)?/(\d{1,20})(?:/|$)"
)
_ID_RE = re.compile(r"^\d{1,20}$")
_TIMEOUT = 15.0
_DEADLINE_S = 25.0
_CACHE_TTL = 600.0
_CACHE_SIZE = 64
_POST_PARAMS = {
    "tweet.fields": (
        "created_at,public_metrics,note_tweet,article,entities,referenced_tweets,"
        "attachments,lang,in_reply_to_user_id"
    ),
    "expansions": (
        "author_id,attachments.media_keys,attachments.poll_ids,referenced_tweets.id,"
        "referenced_tweets.id.author_id,in_reply_to_user_id"
    ),
    "media.fields": "type,url,preview_image_url,alt_text,duration_ms,variants",
    "user.fields": "username,name,profile_image_url",
    "poll.fields": "options,voting_status,end_datetime",
}
_COUNTS: tuple[tuple[Icon, str], ...] = (
    ("replies", "回复"),
    ("reposts", "转发"),
    ("quotes", "引用"),
    ("likes", "赞"),
    ("views", "浏览"),
)
_COUNTS_IN_TEXT = ("赞", "转发", "引用", "回复", "浏览")
_GONE_ERROR_MARKERS = (
    "resource-not-found",
    "not-found",
    "not-authorized-for-resource",
    "not-authorized",
    "protected",
    "suspended",
    "deleted",
)

_cache: OrderedDict[str, tuple[float, Post]] = OrderedDict()


def post_id(ref: str) -> str | None:
    """从 X/Twitter 帖子链接或纯数字 ID 提取 status id，非帖子链接返回 None。"""
    ref = ref.strip()
    if _ID_RE.match(ref):
        return ref
    try:
        url = httpx.URL(ref if "://" in ref else f"https://{ref}")
        host = url.host.lower()
    except httpx.InvalidURL, UnicodeError, ValueError:
        return None
    if host not in HOSTS:
        return None
    match = _STATUS_RE.match(url.path)
    return match.group(1) if match else None


def card_key(url: httpx.URL) -> str | None:
    pid = post_id(str(url))
    return f"x:{pid}" if pid is not None else None


async def read_post(
    pid: str,
    *,
    proxy: str | None = None,
    bearer_token: str | None = None,
) -> Post:
    """读取单条 X 帖子（含对话串与引用帖），FxTwitter 优先、X API v2 兜底。"""
    key = f"post:{pid}"
    if (cached := _cache_get(key)) is not None:
        return cached
    post = await _fetch_fx(pid, proxy=proxy)
    if post is None:
        if not bearer_token:
            raise LinkCardError("FxTwitter 暂时读不到这条帖子，也没有配置 X API Token")
        payload = await _api_get(
            f"/2/tweets/{pid}", _POST_PARAMS, bearer_token=bearer_token, proxy=proxy
        )
        post = parse_api_post(payload)
    return _cache_put(key, post)


async def card(
    _client: httpx.AsyncClient,
    url: httpx.URL,
    *,
    proxy: str | None = None,
    bearer_token: str | None = None,
) -> Post | None:
    pid = post_id(str(url))
    if pid is None:
        return None
    return await read_post(pid, proxy=proxy, bearer_token=bearer_token)


async def _fetch_fx(pid: str, *, proxy: str | None = None) -> Post | None:
    try:
        async with guarded_client(request_timeout=_TIMEOUT, proxy=proxy) as client:
            resp = await bounded_request(
                client,
                "GET",
                f"{FX_API}/2/thread/{pid}",
                max_bytes=MAX_JSON_BYTES,
                deadline_s=_DEADLINE_S,
                headers={"User-Agent": USER_AGENT},
            )
    except (httpx.HTTPError, TimeoutError) as exc:
        logger.warning(f"fxtwitter failed for {pid}: {exc!r}")
        return None
    if resp.capped:
        logger.warning(f"fxtwitter response for {pid} exceeded size cap")
        return None
    payload = parse_json(resp.content)
    if payload is None:
        return None
    return parse_fx_thread(payload)


def parse_fx_thread(payload: object) -> Post | None:
    """解析 FxTwitter ``/2/thread/{id}`` 响应。

    帖子不存在或受限时抛出 :class:`PostGone`。
    """
    answer = as_dict(payload)
    if answer.get("code") == 404:
        raise PostGone("帖子不存在或已删除")
    status = as_dict(answer.get("status"))
    if status.get("type") == "tombstone":
        raise PostGone(_gone_reason(status.get("reason")))
    post = _fx_post(status)
    if post is None:
        return None
    post.via = "fxtwitter"
    quote = as_dict(status.get("quote"))
    if quote.get("type") == "tombstone":
        post.quote_gone = _gone_reason(quote.get("reason"))
    else:
        post.quote = _fx_post(quote)
    status_id = as_text(status.get("id"))
    if status_id.isdigit():
        at = int(status_id)
        for item in as_list(answer.get("thread")):
            s = as_dict(item)
            other = _fx_post(s)
            sid = as_text(s.get("id"))
            if other is not None and sid.isdigit() and (n := int(sid)) != at:
                (post.above if n < at else post.below).append(other)
    return post


def _fx_post(s: dict[str, Any]) -> Post | None:
    pid, text = s.get("id"), s.get("text")
    if (
        not isinstance(pid, str)
        or not isinstance(text, str)
        or s.get("type") == "tombstone"
    ):
        return None
    author, article = as_dict(s.get("author")), as_dict(s.get("article"))
    paragraphs = [
        as_text(as_dict(b).get("text")).strip()
        for b in as_list(as_dict(article.get("content")).get("blocks"))
    ]
    choices = [as_dict(c) for c in as_list(as_dict(s.get("poll")).get("choices"))]
    handle = as_text(author.get("screen_name"))
    moment = epoch(s.get("created_timestamp"))
    return Post(
        site="x",
        url=_url(handle, pid),
        author=as_text(author.get("name")),
        handle=handle,
        avatar=as_text(author.get("avatar_url")),
        when=cn_minute(moment) if moment else "",
        blocks=[
            Block("text", text),
            Block("title", as_text(article.get("title"))),
            Block(
                "article",
                "\n\n".join(filter(None, paragraphs))
                or as_text(article.get("preview_text")),
            ),
            *(
                Block("option", as_text(c.get("label")), as_count(c.get("count")) or 0)
                for c in choices
            ),
            Block("note", as_text(as_dict(s.get("community_note")).get("text"))),
        ],
        media=_fx_media(as_dict(s.get("media"))),
        counts=_counts(
            s.get("replies"),
            s.get("reposts"),
            s.get("quotes"),
            s.get("likes"),
            s.get("views"),
        ),
        reply_to=as_text(as_dict(s.get("replying_to")).get("screen_name")),
    )


def _fx_media(media: dict[str, Any]) -> list[Media]:
    out: list[Media] = []
    items = as_list(media.get("all")) or as_list(media.get("photos")) + as_list(
        media.get("videos")
    )
    for m in map(as_dict, items):
        kind = m.get("type")
        if kind == "photo" and isinstance(url := m.get("url"), str):
            out.append(Media("photo", _large(url), as_text(m.get("altText"))))
        elif kind in ("video", "gif"):
            thumb = as_text(m.get("thumbnail_url"))
            video = as_text(m.get("url")) if kind == "gif" else ""
            if not thumb and not video:
                continue
            raw_dur = m.get("duration")
            duration = (
                float(raw_dur)
                if isinstance(raw_dur, int | float) and not isinstance(raw_dur, bool)
                else None
            )
            out.append(Media(kind, thumb, duration_s=duration, video=video))
    return out


async def _api_get(
    path: str,
    params: dict[str, str],
    *,
    bearer_token: str,
    proxy: str | None = None,
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {bearer_token}", "User-Agent": USER_AGENT}
    try:
        async with guarded_client(request_timeout=_TIMEOUT, proxy=proxy) as client:
            resp = await bounded_request(
                client,
                "GET",
                X_API + path,
                max_bytes=MAX_JSON_BYTES,
                deadline_s=_DEADLINE_S,
                params=params,
                headers=headers,
            )
    except (httpx.TimeoutException, TimeoutError) as exc:
        raise LinkCardError("X API 超时") from exc
    except httpx.HTTPError as exc:
        raise LinkCardError("X API 无法访问") from exc
    if resp.capped:
        raise LinkCardError("X API 响应过大")
    payload = parse_json(resp.content)
    detail = _api_error(payload) if isinstance(payload, dict) else ""
    if resp.status_code in (404, 410):
        raise PostGone(detail or "帖子不存在或已删除")
    if resp.status_code == 429:
        raise LinkCardError("X API 请求太频繁，稍后再试")
    if resp.status_code in (401, 403):
        suffix = f"：{detail}" if detail else ""
        raise LinkCardError(f"X API 拒绝了请求（HTTP {resp.status_code}{suffix}）")
    if resp.status_code == 402:
        raise LinkCardError("X API 余额不足，需要在 X 开发者后台充值")
    if resp.status_code != 200 or not isinstance(payload, dict):
        suffix = f"：{detail}" if detail else ""
        raise LinkCardError(f"X API 出错（HTTP {resp.status_code}{suffix}）")
    return payload


def parse_api_post(payload: dict[str, Any]) -> Post:
    """解析官方 X API v2 ``GET /2/tweets/{id}`` 响应。"""
    data = payload.get("data")
    if not isinstance(data, dict):
        detail = _api_error(payload)
        if _is_gone_api_error(payload):
            raise PostGone(detail or "帖子不存在、已删除或不公开")
        raise LinkCardError(detail or "X API 未返回帖子数据")
    includes = as_dict(payload.get("includes"))
    users = _by(includes.get("users"), "id")
    media = _by(includes.get("media"), "media_key")
    polls = _by(includes.get("polls"), "id")
    tweets = _by(includes.get("tweets"), "id")
    post = _api_post(data, users, media, polls)
    post.via = "x-api"
    post.reply_to = as_text(
        users.get(str(data.get("in_reply_to_user_id")), {}).get("username")
    )
    for ref in map(as_dict, as_list(data.get("referenced_tweets"))):
        if ref.get("type") == "quoted":
            quoted = tweets.get(str(ref.get("id")))
            if quoted is None:
                post.quote_gone = "不可用"
            else:
                post.quote = _api_post(quoted, users, media, polls)
    return post


def _is_gone_api_error(payload: dict[str, Any]) -> bool:
    for err in map(as_dict, as_list(payload.get("errors"))):
        combined = " ".join(
            as_text(err.get(k)).lower() for k in ("type", "title", "detail")
        )
        if any(marker in combined for marker in _GONE_ERROR_MARKERS):
            return True
    return False


def _api_post(
    t: dict[str, Any],
    users: Mapping[str, dict[str, Any]],
    media: Mapping[str, dict[str, Any]],
    polls: Mapping[str, dict[str, Any]],
) -> Post:
    author = users.get(str(t.get("author_id")), {})
    handle = as_text(author.get("username"))
    source = as_dict(t.get("note_tweet")) or t
    metrics = as_dict(t.get("public_metrics"))
    attachments = as_dict(t.get("attachments"))
    options = [
        as_dict(o)
        for pid in as_list(attachments.get("poll_ids"))
        for o in as_list(polls.get(str(pid), {}).get("options"))
    ]
    return Post(
        site="x",
        url=_url(handle, str(t.get("id") or "")),
        author=as_text(author.get("name")),
        handle=handle,
        avatar=as_text(author.get("profile_image_url")),
        when=_iso_minute(t.get("created_at")),
        blocks=[
            Block(
                "text",
                _expand_links(
                    as_text(source.get("text")), as_dict(source.get("entities"))
                ),
            ),
            Block("title", as_text(as_dict(t.get("article")).get("title"))),
            *(
                Block("option", as_text(o.get("label")), as_count(o.get("votes")) or 0)
                for o in options
            ),
        ],
        media=_api_media(
            [media.get(str(key), {}) for key in as_list(attachments.get("media_keys"))]
        ),
        counts=_counts(
            metrics.get("reply_count"),
            metrics.get("retweet_count", metrics.get("repost_count")),
            metrics.get("quote_count"),
            metrics.get("like_count"),
            metrics.get("impression_count"),
        ),
    )


def _api_media(items: list[dict[str, Any]]) -> list[Media]:
    out: list[Media] = []
    for m in items:
        kind = m.get("type")
        if kind == "photo" and isinstance(url := m.get("url"), str):
            out.append(Media("photo", _large(url), as_text(m.get("alt_text"))))
        elif kind in ("video", "animated_gif"):
            preview = as_text(m.get("preview_image_url"))
            video = _best_mp4(m.get("variants")) if kind == "animated_gif" else ""
            if not preview and not video:
                continue
            ms = m.get("duration_ms")
            duration = (
                ms / 1000
                if isinstance(ms, int | float) and not isinstance(ms, bool) and ms > 0
                else None
            )
            out.append(
                Media(
                    "video" if kind == "video" else "gif",
                    preview,
                    duration_s=duration,
                    video=video,
                )
            )
    return out


def _best_mp4(variants: object) -> str:
    mp4s: list[tuple[int, str]] = []
    for item in map(as_dict, as_list(variants)):
        if item.get("content_type") == "video/mp4" and (
            url := as_text(item.get("url"))
        ):
            rate = as_count(item.get("bit_rate")) or 0
            mp4s.append((rate, url))
    if not mp4s:
        return ""
    mp4s.sort(key=lambda pair: pair[0], reverse=True)
    return mp4s[0][1]


def _expand_links(text: str, entities: dict[str, Any]) -> str:
    for u in map(as_dict, as_list(entities.get("urls"))):
        if isinstance(short := u.get("url"), str):
            replacement = (
                "" if u.get("media_key") else as_text(u.get("expanded_url")) or short
            )
            text = text.replace(short, replacement)
    return text.strip()


def images(post: Post) -> list[Media]:
    """按 :func:`format_post` 展示顺序收集帖子、引用帖及对话串的媒体列表。"""
    quoted = post.quote.media if post.quote else []
    rest = [m for p in (*post.above, *post.below) for m in p.media]
    return [*post.media, *quoted, *rest]


def format_post(
    post: Post,
    *,
    attached_images: Mapping[int, int] | None = None,
) -> str:
    """将 X 帖子（含引用帖与对话串）排成结构化纯文本，供 ``zssm`` 解释使用。

    ``attached_images`` 为 ``images(post)`` 下标（0 起）到实际送进模型的 ``[图片 N]``
    编号的映射；未命中该映射的媒体标注为未附上，避免模型引用不存在的图片编号。
    """
    mapping = attached_images or {}
    lines = _post_lines(post, media_offset=0, attached_images=mapping)
    others = [*post.above, *post.below]
    if others:
        lines += ["", f"同一对话里的其他帖子（共 {len(others)} 条，按时间）："]
    quoted_count = len(post.quote.media) if post.quote else 0
    offset = len(post.media) + quoted_count
    for k, p in enumerate(others, 1):
        lines += [
            "",
            f"【第 {k} 条】{p.who}{_short_when(p)}",
            *_body_lines(p, media_offset=offset, attached_images=mapping),
        ]
        offset += len(p.media)
    return "\n".join(lines)


def _post_lines(
    post: Post,
    *,
    media_offset: int,
    attached_images: Mapping[int, int],
) -> list[str]:
    lines = [f"作者：{post.who}"]
    if post.when:
        lines.append(f"发布时间：{post.when}（北京时间）")
    if shown := _stats(post):
        lines.append(f"数据：{shown}")
    if post.reply_to:
        lines.append(f"回复给：@{post.reply_to}")
    return [
        *lines,
        "",
        *_body_lines(post, media_offset=media_offset, attached_images=attached_images),
    ]


def _body_lines(
    post: Post,
    *,
    media_offset: int,
    attached_images: Mapping[int, int],
) -> list[str]:
    said = {b.kind: b.text for b in post.blocks}
    lines = [said.get("text") or "（没有文字）"]
    title, article = said.get("title", ""), said.get("article", "")
    if title or article:
        lines += ["", f"文章《{title}》：" if title else "文章：", article]
    if options := [b for b in post.blocks if b.kind == "option"]:
        lines += ["", f"投票（共 {cn_count(sum(b.votes for b in options))} 票）："]
        lines += [f"- {b.text}：{cn_count(b.votes)}" for b in options]
    if post.media:
        lines += ["", "附件："]
        for i, m in enumerate(post.media):
            idx = media_offset + i
            if (img_no := attached_images.get(idx)) is not None:
                lines.append(f"- [图片 {img_no}]：{media_label(m)}")
            else:
                lines.append(f"- {media_label(m)}（未附上图片）")
    if note := said.get("note"):
        lines += ["", f"社区笔记：{note}"]
    if post.quote:
        quoted = "\n".join(
            _post_lines(
                post.quote,
                media_offset=media_offset + len(post.media),
                attached_images=attached_images,
            )
        ).split("\n")
        lines += [
            "",
            "引用的帖子：",
            *(f"> {line}" if line else ">" for line in quoted),
        ]
    elif post.quote_gone:
        lines += ["", f"引用的帖子：{post.quote_gone}"]
    return lines


def _short_when(post: Post) -> str:
    return f" {post.when[5:]}（北京时间）" if post.when else ""


def _stats(post: Post) -> str:
    shown = {c.label: c.shown for c in post.counts}
    return " · ".join(
        f"{label} {shown[label]}" for label in _COUNTS_IN_TEXT if label in shown
    )


def _url(handle: str, pid: str) -> str:
    return f"https://x.com/{handle or 'i'}/status/{pid}"


def _counts(*values: object) -> list[Count]:
    named = zip(_COUNTS, values, strict=True)
    return [
        Count(icon, label, cn_count(n))
        for (icon, label), v in named
        if (n := as_count(v)) is not None
    ]


def _large(url: str) -> str:
    try:
        u = httpx.URL(url)
        host = u.host
    except httpx.InvalidURL, UnicodeError, ValueError:
        return url
    if host != "pbs.twimg.com":
        return url
    return str(u.copy_set_param("name", "large"))


def _gone_reason(reason: object) -> str:
    reasons = {
        "deleted": "帖子已删除",
        "suspended": "作者账号已被封禁",
        "private": "作者设为仅关注者可见",
        "blocked": "作者屏蔽了访问",
    }
    return reasons.get(str(reason), "帖子不可用")


def _api_error(payload: dict[str, Any]) -> str:
    for err in (payload, *map(as_dict, as_list(payload.get("errors")))):
        if text := err.get("detail") or err.get("title") or err.get("message"):
            return str(text)[:200]
    return ""


def _by(items: object, key: str) -> dict[str, dict[str, Any]]:
    return {str(i[key]): i for i in map(as_dict, as_list(items)) if key in i}


def _iso_minute(stamp: object) -> str:
    try:
        return cn_minute(datetime.fromisoformat(as_text(stamp)))
    except ValueError:
        return ""


def _cache_get(key: str) -> Post | None:
    entry = _cache.get(key)
    if entry is None:
        return None
    stored_at, value = entry
    if time.monotonic() - stored_at > _CACHE_TTL:
        del _cache[key]
        return None
    _cache.move_to_end(key)
    return value


def _cache_put(key: str, value: Post) -> Post:
    _cache[key] = (time.monotonic(), value)
    _cache.move_to_end(key)
    while len(_cache) > _CACHE_SIZE:
        _cache.popitem(last=False)
    return value
