"""YouTube 链接卡片适配器：解析 watch 页 ``ytInitialData`` 与 Android player 时长。"""

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from html import unescape
import re
from typing import Any

import httpx

from src.plugins.zssm.linkcard.models import (
    MAX_HTML_BYTES,
    Block,
    Count,
    Media,
    Post,
    as_dict,
    cn_count,
)

from .common import embedded_json, optional_get, optional_json

HOSTS = ("www.youtube.com", "youtube.com", "m.youtube.com", "youtu.be")
_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YT_ID_PATHS = frozenset({"shorts", "live", "embed"})
_YT_INITIAL_DATA_RE = re.compile(r"var ytInitialData = ")
_YT_COVER_RE = re.compile(
    r'<meta property="og:image" content="(https://i\.ytimg\.com/[^"]+)"'
)
_YT_VIEWS_RE = re.compile(r"([\d,]{1,20})\s*次观看")
_YT_PLAYER = "https://www.youtube.com/youtubei/v1/player"
_YT_ANDROID_CLIENT = {
    "clientName": "ANDROID",
    "clientVersion": "20.10.38",
    "androidSdkVersion": 30,
    "hl": "zh-CN",
}
_YT_ANDROID_UA = "com.google.android.youtube/20.10.38 (Linux; U; Android 11) gzip"


@dataclass(slots=True)
class _Watch:
    title: str
    channel: str
    avatar: str
    subscribers: str
    date: str
    views: str
    likes: str
    description: str


def card_key(url: httpx.URL) -> str | None:
    vid = _youtube_video_id(url)
    return f"youtube:{vid}" if vid is not None else None


async def card(client: httpx.AsyncClient, url: httpx.URL) -> Post | None:
    vid = _youtube_video_id(url)
    if vid is None:
        return None
    player_task = asyncio.create_task(_youtube_player(client, vid))
    try:
        resp = await optional_get(
            client,
            f"https://www.youtube.com/watch?v={vid}&hl=zh-CN",
            "youtube watch",
            max_bytes=MAX_HTML_BYTES,
        )
        watch = _parse_watch(resp.text) if resp is not None else None
        if watch is None or resp is None:
            return None
        player = await player_task
    finally:
        if not player_task.done():
            player_task.cancel()
            await asyncio.gather(player_task, return_exceptions=True)
    cover = _YT_COVER_RE.search(resp.text)
    seconds = str(as_dict(as_dict(player).get("videoDetails")).get("lengthSeconds"))
    views = _YT_VIEWS_RE.fullmatch(watch.views)
    counts = [
        Count(
            "plays",
            "播放",
            cn_count(int(views[1].replace(",", ""))) if views else watch.views,
        ),
        Count("likes", "赞", watch.likes),
    ]
    return Post(
        site="youtube",
        url=f"https://www.youtube.com/watch?v={vid}",
        author=watch.channel,
        avatar=watch.avatar,
        when=watch.date,
        facts=[watch.subscribers] if watch.subscribers else [],
        blocks=[Block("title", watch.title), Block("text", watch.description)],
        media=[
            Media(
                "video",
                unescape(cover[1])
                if cover
                else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                duration_s=int(seconds) if seconds.isdecimal() else None,
            )
        ],
        counts=[c for c in counts if c.shown],
    )


async def _youtube_player(client: httpx.AsyncClient, vid: str) -> Any:
    return await optional_json(
        client,
        "POST",
        _YT_PLAYER,
        "youtube player",
        params={"prettyPrint": "false"},
        json_body_arg={"context": {"client": _YT_ANDROID_CLIENT}, "videoId": vid},
        headers={"User-Agent": _YT_ANDROID_UA},
    )


def _youtube_video_id(url: httpx.URL) -> str | None:
    segments = [s for s in url.path.split("/") if s]
    if url.host.lower() == "youtu.be":
        vid = segments[0] if segments else ""
    elif url.path == "/watch":
        vid = url.params.get("v", "")
    else:
        vid = segments[1] if len(segments) >= 2 and segments[0] in _YT_ID_PATHS else ""
    return vid if _YT_ID_RE.match(vid) else None


def _parse_watch(html: str) -> _Watch | None:
    data = embedded_json(html, _YT_INITIAL_DATA_RE)
    primary = next(_find_key(data, "videoPrimaryInfoRenderer"), None) or {}
    title = _yt_text(primary.get("title"))
    if not title:
        return None
    secondary = next(_find_key(data, "videoSecondaryInfoRenderer"), None) or {}
    owner = (secondary.get("owner") or {}).get("videoOwnerRenderer") or {}
    like_button = next(_find_key(primary, "likeButtonViewModel"), None)
    avatars = (owner.get("thumbnail") or {}).get("thumbnails") or [{}]
    return _Watch(
        title=title,
        channel=_yt_text(owner.get("title")),
        avatar=str(avatars[-1].get("url") or ""),
        subscribers=_yt_text(owner.get("subscriberCountText")),
        date=_yt_text(primary.get("dateText")),
        views=_yt_text(
            ((primary.get("viewCount") or {}).get("videoViewCountRenderer") or {}).get(
                "viewCount"
            )
        ),
        likes=next(
            (
                t
                for t in _find_key(like_button, "title")
                if isinstance(t, str) and t[:1].isdecimal()
            ),
            "",
        ),
        description=_yt_text(secondary.get("attributedDescription")).strip(),
    )


def _find_key(node: object, key: str) -> Iterator[Any]:
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                yield v
            yield from _find_key(v, key)
    elif isinstance(node, list):
        for v in node:
            yield from _find_key(v, key)


def _yt_text(node: object) -> str:
    if not isinstance(node, dict):
        return ""
    if isinstance(text := node.get("simpleText") or node.get("content"), str):
        return text
    return "".join(
        str(r.get("text", "")) for r in node.get("runs") or () if isinstance(r, dict)
    )
