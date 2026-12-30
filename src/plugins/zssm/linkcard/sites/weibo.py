"""微博链接卡片适配器：通过访客握手拿 SUB cookie 后读取 JSON 状态与长微博接口。"""

import asyncio
from datetime import datetime
from html import unescape
import re

import httpx

from src.plugins.zssm.linkcard.models import (
    CN_TZ,
    MAX_COUNT,
    Block,
    Count,
    Icon,
    Media,
    Post,
    PostGone,
    as_count,
    as_dict,
    as_list,
    as_text,
    cn_count,
    cn_minute,
)

from .common import json_body, main_request, optional_json

HOSTS = ("weibo.com", "www.weibo.com", "m.weibo.cn", "weibo.cn")
_WEIBO = "https://weibo.com"
_VISITOR = "https://passport.weibo.com/visitor/genvisitor2"
_VISITOR_FORM = {"cb": "visitor_gray_callback", "tid": "", "from": "weibo"}
_HEADERS = {"Referer": "https://weibo.com/"}
_PATH_RE = re.compile(r"^/(?:\d{1,20}|(?:\d/)?detail|status)/([0-9A-Za-z]{1,20})/?$")
_MID_RE = re.compile(r"\d{1,20}")
_BID_RE = re.compile(r"[0-9A-Za-z]{8,9}")
_TCN_RE = re.compile(r"https?://t\.cn/[0-9A-Za-z]{1,16}")
_TAG_RE = re.compile(r"<[^<>]*>")
_GONE_CODE = 20101
_MAX_LINKS = 50
_MAX_URL_CHARS = 500


def card_key(url: httpx.URL) -> str | None:
    post_id = _post_id(url.path)
    return f"weibo:{post_id}" if post_id is not None else None


async def card(client: httpx.AsyncClient, url: httpx.URL) -> Post | None:
    status = await _status(client, url)
    if status is None:
        return None
    original = as_dict(status.get("retweeted_status"))
    long_text, original_long_text = await asyncio.gather(
        _long_text(client, status), _long_text(client, original)
    )
    post = _card_post(status, long_text)
    if original.get("user"):
        post.quote = _card_post(original, original_long_text)
    elif original:
        post.quote_gone = _body(original, None) or "原微博看不到了"
    return post


def _card_post(status: dict, long_text: dict | None) -> Post:
    user = as_dict(status.get("user"))
    region = as_text(status.get("region_name")).strip()
    moment = _moment(status.get("created_at"))
    strategy = as_dict(status.get("number_display_strategy"))
    counts: tuple[tuple[Icon, str, str], ...] = (
        ("reposts", "转发", "reposts_count"),
        ("replies", "评论", "comments_count"),
        ("likes", "赞", "attitudes_count"),
    )
    videos = [
        Media("video", _https(v.get("page_pic")), duration_s=_seconds(v))
        for v in _videos(status)
    ]
    return Post(
        site="weibo",
        url=_link(status),
        author=as_text(user.get("screen_name")) or "微博用户",
        avatar=_https(user.get("avatar_large")),
        when=cn_minute(moment) if moment else "",
        facts=[region] if region else [],
        blocks=[Block("text", _body(status, long_text))],
        media=[*(Media("photo", link) for link in _pictures(status)), *videos],
        counts=[
            Count(icon, label, _shown_count(n, strategy))
            for icon, label, key in counts
            if (n := as_count(status.get(key))) is not None
        ],
    )


def _link(status: dict) -> str:
    return f"{_WEIBO}/{_uid(status)}/{as_text(status.get('mblogid'))}"


def _uid(status: dict) -> str:
    user = as_dict(status.get("user"))
    return _id(user.get("idstr")) or _id(user.get("id"))


def _mid(status: dict) -> str:
    return _id(status.get("idstr")) or _id(status.get("mid"))


async def _status(client: httpx.AsyncClient, url: httpx.URL) -> dict | None:
    post_id = _post_id(url.path)
    if post_id is None:
        return None
    visitor = await main_request(
        client,
        "POST",
        _VISITOR,
        "weibo visitor handshake",
        data=_VISITOR_FORM,
    )
    if (
        visitor is None
        or visitor.status_code != 200
        or not any(c.name == "SUB" for c in visitor.cookies.jar)
    ):
        return None
    resp = await main_request(
        client,
        "GET",
        f"{_WEIBO}/ajax/statuses/show",
        "weibo status",
        params={"id": post_id, "locale": "zh-CN"},
        headers=_HEADERS,
    )
    status = json_body(resp)
    if not isinstance(status, dict):
        return None
    message = as_text(status.get("message"))
    if status.get("ok") == 0 and (
        status.get("error_code") == _GONE_CODE
        or "不存在" in message
        or "删除" in message
    ):
        raise PostGone("这条微博不存在或已被删除")
    bid = as_text(status.get("mblogid"))
    if (
        status.get("ok") != 1
        or not _uid(status)
        or not _mid(status)
        or not _BID_RE.fullmatch(bid)
    ):
        return None
    if not isinstance(status.get("text_raw"), str) and not isinstance(
        status.get("text"), str
    ):
        return None
    return status


def _post_id(path: str) -> str | None:
    match = _PATH_RE.match(path)
    if match is None:
        return None
    post_id = match.group(1)
    if _MID_RE.fullmatch(post_id):
        return post_id
    # 排除 /<uid>/myfollow 等纯小写英文路径，同时允许包含数字的小写 base62 bid
    if _BID_RE.fullmatch(post_id) and not (post_id.isalpha() and post_id.islower()):
        return post_id
    return None


async def _long_text(client: httpx.AsyncClient, status: dict) -> dict | None:
    bid = as_text(status.get("mblogid"))
    if status.get("isLongText") is not True or not _BID_RE.fullmatch(bid):
        return None
    data = await optional_json(
        client,
        "GET",
        f"{_WEIBO}/ajax/statuses/longtext",
        "weibo long text",
        params={"id": bid},
        headers=_HEADERS,
    )
    found = as_dict(as_dict(data).get("data"))
    if (
        isinstance(found.get("longTextContent"), str)
        and found["longTextContent"].strip()
    ):
        return found
    return None


def _shown_count(n: int, strategy: dict) -> str:
    floor = as_count(strategy.get("display_text_min_number"))
    shown = as_text(strategy.get("display_text"))
    return shown if floor and shown and n >= floor else cn_count(n)


def _body(status: dict, long_text: dict | None) -> str:
    if long_text is not None:
        text = long_text["longTextContent"]
    elif isinstance(raw := status.get("text_raw"), str):
        text = raw
    else:
        text = _plain(as_text(status.get("text")))
    titles: dict[str, str] = {}
    structs = [
        *as_list(status.get("url_struct")),
        *as_list(as_dict(long_text).get("url_struct")),
    ]
    for struct in structs[:_MAX_LINKS]:
        link = as_dict(struct)
        short, title = (
            as_text(link.get("short_url")),
            as_text(link.get("url_title")).strip(),
        )
        if short and title and title != "网页链接":
            titles.setdefault(short, title)
    text = _TCN_RE.sub(
        lambda m: f"{m[0]}（{titles[m[0]]}）" if m[0] in titles else m[0], text
    )
    return text.replace("\u200b", "").strip()


def _pictures(status: dict) -> list[str]:
    infos = as_dict(status.get("pic_infos"))
    found = [
        infos.get(pic_id)
        for pic_id in as_list(status.get("pic_ids"))
        if isinstance(pic_id, str)
    ]
    found += [
        as_dict(item).get("data")
        for item in as_list(as_dict(status.get("mix_media_info")).get("items"))
        if as_dict(item).get("type") == "pic"
    ]
    urls: list[str] = []
    for info in found:
        if url := _https(as_dict(as_dict(info).get("large")).get("url")):
            urls.append(url)
    return list(dict.fromkeys(urls))


def _https(url: object) -> str:
    if (
        isinstance(url, str)
        and url.startswith(("https://", "http://"))
        and len(url) <= _MAX_URL_CHARS
    ):
        return "https://" + url.partition("://")[2]
    return ""


def _videos(status: dict) -> list[dict]:
    cards = [status.get("page_info")]
    cards += [
        as_dict(item).get("data")
        for item in as_list(as_dict(status.get("mix_media_info")).get("items"))
    ]
    videos: list[dict] = []
    seen: set[str] = set()
    for item in cards:
        if not isinstance(item, dict) or item.get("object_type") != "video":
            continue
        if not isinstance(item.get("media_info"), dict):
            continue
        if key := as_text(item.get("object_id")):
            if key in seen:
                continue
            seen.add(key)
        videos.append(item)
    return videos


def _seconds(card: dict) -> float | None:
    duration = card["media_info"].get("duration")
    if (
        isinstance(duration, int | float)
        and not isinstance(duration, bool)
        and 0 < duration < MAX_COUNT
    ):
        return float(duration)
    return None


def _moment(stamp: object) -> datetime | None:
    if not isinstance(stamp, str) or len(stamp) > 64:
        return None
    try:
        return datetime.strptime(stamp, "%a %b %d %H:%M:%S %z %Y").astimezone(CN_TZ)
    except ValueError, OverflowError:
        return None


def _plain(html: str) -> str:
    return unescape(_TAG_RE.sub("", html)).strip()


def _id(value: object) -> str:
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 10**20:
        return str(value)
    return value if isinstance(value, str) and _MID_RE.fullmatch(value) else ""
