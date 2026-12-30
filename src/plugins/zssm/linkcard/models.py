"""链接卡片统一数据模型、异常定义与通用解析/格式化工具。"""

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
import re
from typing import Literal
from zoneinfo import ZoneInfo

import httpx

CN_TZ = ZoneInfo("Asia/Shanghai")
MAX_COUNT = 10**15
MB = 1024 * 1024
MAX_HTML_BYTES = 5 * MB

_META_CHARSET_RE = re.compile(
    rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_\-]+)""",
    re.IGNORECASE,
)

type Site = Literal["x", "weibo", "xiaohongshu", "bilibili", "reddit", "youtube"]
type BlockKind = Literal["title", "text", "markdown", "article", "option", "note"]
type Icon = Literal[
    "replies",
    "reposts",
    "quotes",
    "likes",
    "views",
    "upvotes",
    "favorites",
    "plays",
    "coins",
    "danmaku",
    "shares",
]


class LinkCardError(Exception):
    """链接卡片抓取、渲染或校验过程中的可展示错误。"""


class PostGone(LinkCardError):
    """目标帖子已删除、设为私密、被封禁或确定不存在。"""


class MediaTooLarge(LinkCardError):
    """待下载的附件超过体积上限。"""


@dataclass(slots=True)
class Media:
    kind: Literal["photo", "video", "gif"]
    url: str
    """图片地址，或视频/GIF 的封面预览图地址。"""
    alt: str = ""
    duration_s: float | None = None
    video: str = ""
    """动图对应的 mp4 源地址（如 X 的 GIF）。"""


@dataclass(slots=True)
class Block:
    """帖子正文里的一段文本，可单独参与翻译与展示。"""

    kind: BlockKind
    text: str
    votes: int = 0


@dataclass(slots=True)
class Count:
    icon: Icon
    label: str
    shown: str


@dataclass(slots=True)
class Post:
    site: Site
    url: str
    author: str
    handle: str = ""
    avatar: str = ""
    when: str = ""
    facts: list[str] = field(default_factory=list)
    blocks: list[Block] = field(default_factory=list)
    media: list[Media] = field(default_factory=list)
    counts: list[Count] = field(default_factory=list)
    quote: "Post | None" = None
    quote_gone: str = ""
    above: list["Post"] = field(default_factory=list)
    below: list["Post"] = field(default_factory=list)
    reply_to: str = ""
    via: str = ""

    @property
    def who(self) -> str:
        """展示用的 ``作者（@handle）`` 形式。"""
        if self.author and self.handle:
            return f"{self.author}（@{self.handle}）"
        return f"@{self.handle}" if self.handle else self.author or "未知作者"


type ReaderFn = Callable[[httpx.AsyncClient, httpx.URL], Awaitable[Post | str | None]]


@dataclass(frozen=True, slots=True)
class CardReader:
    """描述某个站点如何识别链接并读取成 :class:`Post`。"""

    key: Callable[[httpx.URL], str | None]
    read: ReaderFn


@dataclass(frozen=True, slots=True)
class CardTarget:
    url: str
    key: str


def as_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def as_list(value: object) -> list:
    return value if isinstance(value, list) else []


def as_text(value: object) -> str:
    return value if isinstance(value, str) else ""


def as_count(value: object) -> int | None:
    return (
        value
        if isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value < MAX_COUNT
        else None
    )


def epoch(value: object, *, ms: bool = False) -> datetime | None:
    """将秒/毫秒级时间戳转为北京时间，非有效时间戳返回 None。"""
    if (
        isinstance(value, str)
        and value.isascii()
        and value.isdigit()
        and len(value) < 16
    ):
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value / 1000 if ms else value, tz=CN_TZ)
    except OverflowError, OSError, ValueError:
        return None


def cn_minute(moment: datetime) -> str:
    """北京时间 ``YYYY-MM-DD HH:MM``，用于卡片底部时间戳。"""
    return f"{moment.astimezone(CN_TZ):%Y-%m-%d %H:%M}"


def cn_time(moment: datetime) -> str:
    """带时区标注的北京时间，供纯文本上下文展示。"""
    return f"{cn_minute(moment)}（北京时间）"


def fmt_duration(seconds: int) -> str:
    hours, rest = divmod(max(0, seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def cn_count(value: int) -> str:
    if value >= 100_000_000:
        return f"{value / 100_000_000:.1f}亿"
    if value >= 10_000:
        return f"{value / 10_000:.1f}万"
    return str(value)


def media_label(media: Media) -> str:
    if media.kind == "photo":
        return f"图片（{media.alt}）" if media.alt else "图片"
    label = "GIF 动图的封面" if media.kind == "gif" else "视频封面"
    if media.duration_s:
        label += f"，时长 {fmt_duration(round(media.duration_s))}"
    return label


async def read_capped(chunks: AsyncIterator[bytes], limit: int) -> tuple[bytes, bool]:
    """最多读取 ``limit`` 字节，返回 ``(数据, 是否超出上限被截断)``。"""
    buf = bytearray()
    async for chunk in chunks:
        buf += chunk
        if len(buf) > limit:
            return bytes(buf[:limit]), True
    return bytes(buf), False


def _charset_alias(charset: str) -> str:
    if charset.lower().replace("-", "") in {"gb2312", "gbk", "x-gbk"}:
        return "gb18030"
    return charset


def decode_html(data: bytes, declared: str | None = None) -> str:
    """解码 HTML 字节，优先识别 BOM、HTTP 声明字符集与 ``<meta charset>``。"""
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    if not declared and (match := _META_CHARSET_RE.search(data[:4096])):
        declared = match.group(1).decode("ascii", errors="ignore")
    candidates = [c for c in (declared, "utf-8", "gb18030") if c]
    for charset in candidates:
        try:
            return data.decode(_charset_alias(charset))
        except UnicodeDecodeError, LookupError:
            continue
    return data.decode(_charset_alias(declared or "utf-8"), errors="replace")
