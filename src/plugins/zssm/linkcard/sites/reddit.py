"""Reddit 链接卡片适配器：优先走 Arctic Shift 存档 API，缺失时回退 vxReddit 摘要。"""

from dataclasses import dataclass
import html
import re
from typing import Literal

import httpx
from lxml import html as lxml_html
from lxml.etree import ParserError

from src.plugins.zssm.linkcard.models import (
    Block,
    Count,
    Icon,
    Media,
    Post,
    as_dict,
    as_list,
    as_text,
    cn_count,
    cn_minute,
    epoch,
)

from .common import API_HEADERS, optional_get, optional_json

HOSTS = (
    "reddit.com",
    "www.reddit.com",
    "old.reddit.com",
    "new.reddit.com",
    "np.reddit.com",
    "m.reddit.com",
    "sh.reddit.com",
    "redd.it",
)
_REDDIT = "https://www.reddit.com"
_ARCTIC_SHIFT = "https://arctic-shift.photon-reddit.com/api"
_VXREDDIT = "https://vxreddit.com"
_EMBED_BOT = {
    "User-Agent": "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"
}
_ID_RE = re.compile(r"[a-z0-9]{1,16}")
_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
_SITE_NAME_RE = re.compile(
    r"u/(\S+) on r/(\S+) - \u2b06\ufe0f? ?(-?\d+)(?: \| \U0001f4ac ?(\d+))?"
)
_MEDIA_RE = re.compile(r"!\[(gif|img)\]\([^()\s]*\)")
_GONE = {"[deleted]": "[已删除]", "[removed]": "[已被移除]"}
_TRUSTED_IMAGE_HOSTS = frozenset(
    {"i.redd.it", "preview.redd.it", "external-preview.redd.it", "i.imgur.com"}
)


@dataclass(frozen=True, slots=True)
class _Target:
    post_id: str = ""
    comment_id: str = ""
    share_path: str = ""


@dataclass(slots=True)
class _Embed:
    url: str
    title: str
    facts: str
    subreddit: str
    text: str
    images: list[str]
    author: str = ""
    score: int | None = None
    comments: int | None = None


def card_key(url: httpx.URL) -> str | None:
    target = _target(url)
    if target is None:
        return None
    return f"reddit:{target.post_id or target.share_path}"


async def card(client: httpx.AsyncClient, url: httpx.URL) -> Post | None:
    target = _target(url)
    if target is not None and target.share_path:
        target = _embed_target(await _embed(client, target.share_path))
    if target is None:
        return None
    post_id = target.post_id
    found = _pick_post(await _archive(client, "posts/ids", {"ids": post_id}), post_id)
    if found is not None:
        return _card_post(found)
    summary = await _embed(client, f"/comments/{post_id}")
    return _card_summary(summary, post_id) if summary is not None else None


def _pick_post(posts: list | None, post_id: str) -> dict | None:
    return next(
        (p for p in posts or [] if isinstance(p, dict) and p.get("id") == post_id),
        None,
    )


def _card_post(post: dict, *, depth: int = 0) -> Post:
    origin = _origin(post)
    kind, link = _linked(post)
    removal = post.get("removed_by_category")
    author = as_text(post.get("author"))
    sub = as_text(post.get("subreddit"))
    moment = epoch(post.get("created_utc"))
    if gallery := _gallery(post):
        media = [Media("photo", picture, alt=caption) for picture, caption in gallery]
    elif kind == "image":
        media = [Media("photo", link)]
    elif kind == "video":
        media = [Media("video", _cover(post), duration_s=_video_seconds(post))]
    else:
        media = []
    blocks = [
        Block("title", as_text(post.get("title"))),
        Block("markdown", html.unescape(_post_body(post))),
    ]
    if kind == "page" and origin is post:
        blocks.append(Block("text", link))
    quote = (
        _card_post(origin, depth=depth + 1)
        if origin is not post and depth == 0
        else None
    )
    return Post(
        site="reddit",
        url=_post_url(sub, as_text(post.get("id"))),
        author=f"u/{author}" if author and author != "[deleted]" else "[已删除]",
        when=cn_minute(moment) if moment else "",
        facts=[
            fact
            for fact in (
                f"r/{sub}" if sub else "",
                "NSFW" if post.get("over_18") is True else "",
                ("作者已删除" if removal == "deleted" else "已被移除")
                if removal
                else "",
            )
            if fact
        ],
        blocks=blocks,
        media=media if origin is post else [],
        counts=_counts(_int(post.get("score")), _int(post.get("num_comments"))),
        quote=quote,
    )


def _card_summary(summary: _Embed, post_id: str) -> Post:
    return Post(
        site="reddit",
        url=_post_url(summary.subreddit, post_id),
        author=f"u/{summary.author}" if summary.author else "Reddit",
        facts=[f"r/{summary.subreddit}"] if summary.subreddit else [],
        blocks=[
            Block("title", summary.title),
            Block("markdown", _markdown(summary.text)),
        ],
        media=[Media("photo", link) for link in summary.images],
        counts=_counts(summary.score, summary.comments),
    )


def _counts(score: int | None, comments: int | None) -> list[Count]:
    counts: tuple[tuple[Icon, str, int | None], ...] = (
        ("upvotes", "得分", score),
        ("replies", "评论", comments),
    )
    return [
        Count(icon, label, cn_count(n)) for icon, label, n in counts if n is not None
    ]


def _cover(post: dict) -> str:
    images = as_list(as_dict(post.get("preview")).get("images"))
    source = as_dict(as_dict(images[0]).get("source")) if images else {}
    link = html.unescape(as_text(source.get("url")))
    return link if link.startswith("https://") else ""


def _video_seconds(post: dict) -> int | None:
    return _int(as_dict(as_dict(post.get("media")).get("reddit_video")).get("duration"))


def _target(url: httpx.URL) -> _Target | None:
    parts = [p for p in url.path.removesuffix(".json").split("/") if p]
    if url.host.lower() == "redd.it":
        return _ids(parts[0]) if len(parts) == 1 else None
    lowered = [p.lower() for p in parts]
    if lowered[:1] == ["gallery"]:
        return _ids(parts[1]) if len(parts) == 2 else None
    if len(parts) >= 2 and lowered[0] in ("r", "u", "user"):
        if len(parts) == 4 and lowered[2] == "s":
            if not (_NAME_RE.fullmatch(parts[1]) and _NAME_RE.fullmatch(parts[3])):
                return None
            return _Target(share_path=f"/{lowered[0]}/{parts[1]}/s/{parts[3]}")
        parts, lowered = parts[2:], lowered[2:]
    if lowered[:1] == ["comments"] and 2 <= len(parts) <= 4:
        return _ids(parts[1], parts[3] if len(parts) == 4 else "")
    return None


def _ids(post_id: str, comment_id: str = "") -> _Target | None:
    post_id, comment_id = post_id.lower(), comment_id.lower()
    if not _ID_RE.fullmatch(post_id) or (
        comment_id and not _ID_RE.fullmatch(comment_id)
    ):
        return None
    return _Target(post_id, comment_id)


async def _archive(
    client: httpx.AsyncClient, endpoint: str, params: dict[str, str | int]
) -> list | None:
    answer = await optional_json(
        client,
        "GET",
        f"{_ARCTIC_SHIFT}/{endpoint}",
        f"arctic shift {endpoint}",
        params=params,
        headers=API_HEADERS,
    )
    data = as_dict(answer).get("data")
    return data if isinstance(data, list) else None


async def _embed(client: httpx.AsyncClient, path: str) -> _Embed | None:
    resp = await optional_get(
        client, f"{_VXREDDIT}{path}", "vxreddit", headers=_EMBED_BOT
    )
    return _parse_embed(resp.text) if resp is not None else None


def _parse_embed(page: str) -> _Embed | None:
    try:
        root = lxml_html.fromstring(page)
    except ParserError, ValueError:
        return None
    tags: dict[str, list[str]] = {}
    for meta in root.iter("meta"):
        key, content = meta.get("property"), meta.get("content")
        if key and content:
            tags.setdefault(key, []).append(content.strip())
    site_name = (tags.get("og:site_name") or [""])[0]
    if not site_name:
        return None
    facts, subreddit, author, score, comments = site_name, "", "", None, None
    if match := _SITE_NAME_RE.match(site_name):
        author, subreddit, score, comments = match.groups()
        facts = f"r/{subreddit} · u/{author} · {score} 分" + (
            f" · {comments} 条评论" if comments else ""
        )
    return _Embed(
        url=(tags.get("og:url") or [""])[0],
        title=(tags.get("og:title") or [""])[0],
        facts=facts,
        subreddit=subreddit,
        text=(tags.get("og:description") or [""])[0],
        images=[
            link for link in tags.get("og:image", []) if _host(link) == "i.redd.it"
        ],
        author=author,
        score=int(score) if score else None,
        comments=int(comments) if comments else None,
    )


def _embed_target(embed: _Embed | None) -> _Target | None:
    if embed is None:
        return None
    try:
        target = _target(httpx.URL(embed.url))
    except httpx.InvalidURL, UnicodeError:
        return None
    return target if target is not None and target.post_id else None


def _origin(post: dict) -> dict:
    parents = post.get("crosspost_parent_list")
    return (
        parents[0]
        if isinstance(parents, list) and parents and isinstance(parents[0], dict)
        else post
    )


def _post_body(post: dict) -> str:
    body = as_text(post.get("selftext")).strip()
    return "" if body in _GONE else _markdown(body)


def _linked(post: dict) -> tuple[Literal["image", "video", "page", ""], str]:
    link = as_text(post.get("url"))
    link = _REDDIT + link if link.startswith("/") else link
    if post.get("is_self") is True or not link.startswith(("https://", "http://")):
        return "", ""
    host = _host(link)
    if host in _TRUSTED_IMAGE_HOSTS:
        return "image", link
    if host == "v.redd.it" or post.get("is_video") is True:
        return "video", link
    return "page", link


def _gallery(post: dict) -> list[tuple[str, str]]:
    metadata = as_dict(post.get("media_metadata"))
    images: list[tuple[str, str]] = []
    for item in map(as_dict, as_list(as_dict(post.get("gallery_data")).get("items"))):
        source = as_dict(as_dict(metadata.get(str(item.get("media_id")))).get("s"))
        link = source.get("u") or source.get("gif")
        if isinstance(link, str) and link.startswith("https://"):
            images.append((html.unescape(link), as_text(item.get("caption")).strip()))
    return images


def _markdown(text: str) -> str:
    text = _MEDIA_RE.sub(lambda m: "[动图]" if m.group(1) == "gif" else "[图片]", text)
    return text.replace("&#x200B;", "").strip()


def _post_url(subreddit: str, post_id: str) -> str:
    if _NAME_RE.fullmatch(subreddit):
        return f"{_REDDIT}/r/{subreddit}/comments/{post_id}/"
    return f"{_REDDIT}/comments/{post_id}/"


def _host(link: str) -> str:
    try:
        return httpx.URL(link).host.lower()
    except httpx.InvalidURL, UnicodeError:
        return ""


def _int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) < 10**12:
        return value
    return None
