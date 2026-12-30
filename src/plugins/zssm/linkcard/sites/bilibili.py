"""B 站视频链接卡片适配器：展开 ``b23.tv`` 短链并调用公开 ``/x/web-interface/view``。"""

import re

import httpx

from src.plugins.zssm.linkcard.models import (
    Block,
    Count,
    Icon,
    Media,
    Post,
    PostGone,
    as_count,
    as_dict,
    as_text,
    cn_count,
    cn_minute,
    epoch,
)

from .common import API_HEADERS, json_body, main_request

VIDEO_HOSTS = ("www.bilibili.com", "bilibili.com", "m.bilibili.com")
SHORT_LINK_HOSTS = ("b23.tv", "www.b23.tv", "bili2233.cn")
_BILI_VIDEO_RE = re.compile(r"/video/(BV[0-9A-Za-z]{10}|av\d+)(?:/|$)", re.IGNORECASE)
_BILI_GONE_CODES = frozenset({-404, 62002, 62004, 62012})
_API = "https://api.bilibili.com"


async def short_link(client: httpx.AsyncClient, url: httpx.URL) -> str | None:
    resp = await main_request(
        client,
        "GET",
        url,
        "bilibili short link",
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
    code = url.path.strip("/")
    return f"b23.tv/{code}" if code else None


def card_key(url: httpx.URL) -> str | None:
    match = _BILI_VIDEO_RE.search(url.path)
    return f"bilibili:{match.group(1)}" if match is not None else None


async def card(client: httpx.AsyncClient, url: httpx.URL) -> Post | None:
    match = _BILI_VIDEO_RE.search(url.path)
    if match is None:
        return None
    data = await _view(client, match.group(1))
    return _card_post(data) if data is not None else None


def _card_post(data: dict) -> Post:
    owner, stat = as_dict(data.get("owner")), as_dict(data.get("stat"))
    desc = as_text(data.get("desc")).strip()
    section = as_text(data.get("tname")) or as_text(data.get("tname_v2"))
    counts: tuple[tuple[Icon, str, str], ...] = (
        ("plays", "播放", "view"),
        ("danmaku", "弹幕", "danmaku"),
        ("likes", "赞", "like"),
        ("coins", "投币", "coin"),
        ("favorites", "收藏", "favorite"),
        ("replies", "评论", "reply"),
    )
    cover = as_text(data.get("pic")).replace("http://", "https://", 1)
    when = epoch(data.get("pubdate"))
    raw_duration = data.get("duration")
    duration = (
        float(raw_duration)
        if isinstance(raw_duration, int | float)
        and not isinstance(raw_duration, bool)
        and raw_duration > 0
        else None
    )
    return Post(
        site="bilibili",
        url=f"https://www.bilibili.com/video/{data.get('bvid')}",
        author=as_text(owner.get("name")) or "UP 主",
        avatar=as_text(owner.get("face")).replace("http://", "https://", 1),
        when=cn_minute(when) if when else "",
        facts=[section] if section else [],
        blocks=[
            Block("title", as_text(data.get("title"))),
            Block("text", "" if desc == "-" else desc),
        ],
        media=[Media("video", cover, duration_s=duration)],
        counts=[
            Count(icon, label, cn_count(n))
            for icon, label, key in counts
            if (n := as_count(stat.get(key))) is not None
        ],
    )


async def _view(client: httpx.AsyncClient, vid: str) -> dict | None:
    params = {"bvid": vid} if vid[:2].upper() == "BV" else {"aid": vid[2:]}
    resp = await main_request(
        client,
        "GET",
        f"{_API}/x/web-interface/view",
        "bilibili view",
        params=params,
        headers=API_HEADERS,
    )
    payload = as_dict(json_body(resp, any_status=True))
    code = payload.get("code")
    code = code if isinstance(code, int) and not isinstance(code, bool) else None
    if code in _BILI_GONE_CODES:
        raise PostGone("B 站视频不存在、已删除或需要登录才能看")
    data = payload.get("data")
    return data if code == 0 and isinstance(data, dict) else None
