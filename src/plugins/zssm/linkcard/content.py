"""卡片版面裁剪与文本摘要：将 :class:`Post` 裁成适合单张卡片展示的 :class:`Content`。"""

from dataclasses import dataclass, field
import re

from .models import Block, BlockKind, Media, Post, Site, fmt_duration

SITE_NAMES: dict[Site, str] = {
    "x": "X 帖子",
    "weibo": "微博",
    "xiaohongshu": "小红书笔记",
    "bilibili": "B 站视频",
    "reddit": "Reddit 帖子",
    "youtube": "YouTube 视频",
}
MAX_ABOVE = 3
_MAIN_PHOTOS = 4
_SIDE_PHOTOS = 1
_MAIN_CHARS = 800
_SIDE_CHARS = 300
_MAIN_LINES = 28
_SIDE_LINES = 10
_MAX_RAW_MARKDOWN = 8000
_SUMMARY_CHARS = 60

_MD_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!>~|^])")
_HIDDEN = 0xE000
_MULTI_BLANK = re.compile(r"\n{3,}")
# 线性时间 Markdown 清洗正则（避免嵌套量词回溯）
_MD_CODE_BLOCK = re.compile(r"```[a-zA-Z0-9_+-]*\n?(.*?)(?:```|\Z)", re.DOTALL)
_MD_CODE = re.compile(r"`([^`\n]+)`")
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.MULTILINE)
_MD_BOLD = re.compile(r"\*\*(?!\s)(.+?)(?<!\s)\*\*")
_MD_ITALIC = re.compile(r"(?<![*\w])\*(?![\s*])(.+?)(?<![\s*])\*(?!\*)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_MD_BULLET = re.compile(r"^(\s*)[*+]\s+", re.MULTILINE)
_CODE_SLOT = re.compile(r"\x00(\d+)\x00")


def _strip_card_markdown(text: str) -> str:
    """线性时间清理卡片内 Markdown 修饰符，保护代码块与转义符号。"""
    code: list[str] = []

    def stash(m: re.Match[str]) -> str:
        code.append(m.group(1))
        return f"\x00{len(code) - 1}\x00"

    cleaned = _MD_CODE_BLOCK.sub(stash, text.replace("\x00", ""))
    cleaned = _MD_CODE.sub(stash, cleaned)
    cleaned = _MD_HEADING.sub("", cleaned)
    cleaned = _MD_BOLD.sub(r"\1", cleaned)
    cleaned = _MD_ITALIC.sub(r"\1", cleaned)
    cleaned = _MD_LINK.sub(
        lambda m: m[1] if m[1] == m[2] else f"{m[1]} ({m[2]})", cleaned
    )
    cleaned = _MD_BULLET.sub(r"\1- ", cleaned)
    return _CODE_SLOT.sub(lambda m: code[int(m.group(1))], cleaned).strip()


@dataclass(slots=True)
class Part:
    """帖子里一段独立参与翻译与展示的文本。"""

    kind: BlockKind
    text: str
    left_out: int = 0
    translation: str = ""
    votes: int = 0


@dataclass(slots=True)
class Entry:
    post: Post
    parts: list[Part]
    photos: list[Media]
    quote: "Entry | None" = None
    withheld: str = ""
    photos_unreviewed: bool = False

    @property
    def more_photos(self) -> int:
        return max(0, len(self.post.media) - len(self.photos))


@dataclass(slots=True)
class Content:
    main: Entry
    above: list[Entry] = field(default_factory=list)
    skipped_above: int = 0
    more_below: int = 0

    def entries(self) -> list[Entry]:
        """按阅读顺序返回卡片中的每一条帖子（含各自直接引用的帖子）。"""
        return [
            e
            for top in (*self.above, self.main)
            for e in (top, top.quote)
            if e is not None
        ]


def _part(block: Block, limit: int, max_lines: int) -> Part | None:
    text = block.text.strip()
    if not text:
        return None
    extra_raw = 0
    if block.kind == "markdown":
        if len(text) > _MAX_RAW_MARKDOWN:
            extra_raw = len(text) - _MAX_RAW_MARKDOWN
            text = text[:_MAX_RAW_MARKDOWN]
        masked = _MD_ESCAPE.sub(lambda m: chr(_HIDDEN + ord(m[1])), text)
        stripped = _strip_card_markdown(masked)
        text = re.sub("[\ue000-\ue07f]", lambda m: chr(ord(m[0]) - _HIDDEN), stripped)
    text = _MULTI_BLANK.sub("\n\n", text).strip()
    if not text:
        return None
    if block.kind == "note":
        limit = _SIDE_CHARS
        max_lines = _SIDE_LINES

    total_len = len(text) + extra_raw
    shown = text
    # 先按换行上限裁剪，防止大量空行/短行把整张卡片撑爆像素上限
    lines = shown.splitlines()
    if len(lines) > max_lines:
        shown = "\n".join(lines[:max_lines]).rstrip()
    if len(shown) > limit:
        shown = shown[:limit].rstrip()
    left_out = max(0, total_len - len(shown))
    if left_out:
        shown = shown + "…"
    return Part(block.kind, shown, left_out, votes=block.votes)


def _entry(
    post: Post, limit: int, max_lines: int, photos: int, *, allow_quote: bool = True
) -> Entry:
    parts = [
        part
        for block in post.blocks
        if (part := _part(block, limit, max_lines)) is not None
    ]
    quote = (
        _entry(post.quote, _SIDE_CHARS, _SIDE_LINES, _SIDE_PHOTOS, allow_quote=False)
        if allow_quote and post.quote is not None
        else None
    )
    return Entry(post, parts, post.media[:photos], quote)


def lay_out(post: Post) -> Content:
    """将抓取到的 :class:`Post` 裁剪成卡片内容模型（引用最多嵌套一层）。"""
    return Content(
        main=_entry(post, _MAIN_CHARS, _MAIN_LINES, _MAIN_PHOTOS),
        above=[
            _entry(p, _SIDE_CHARS, _SIDE_LINES, _SIDE_PHOTOS)
            for p in post.above[-MAX_ABOVE:]
        ],
        skipped_above=len(post.above[:-MAX_ABOVE]),
        more_below=len(post.below),
    )


def described(content: Content) -> dict[str, str]:
    """生成写入 ``chat_history`` 的单行摘要（``summary``）与完整文本（``text``）。

    被拦截的帖子隐藏原文与媒体；未展示的媒体与第三方 alt 文本不写入历史。
    """
    main = content.main
    post, name = main.post, SITE_NAMES[main.post.site]
    said = (
        next((p.translation or p.text for p in main.parts), "")
        if not main.withheld
        else main.withheld
    )
    said = " ".join(said.split())
    if len(said) > _SUMMARY_CHARS:
        said = said[:_SUMMARY_CHARS] + "…"
    lines = [
        f"这张图是 {name} 的卡片，内容如下（太长的只到卡片显示的部分）。"
        f"原帖链接：{post.url}"
    ]
    if any(m.kind == "video" for m in main.photos) and not main.photos_unreviewed:
        lines.append("（视频只有封面，没有看过里面的内容）")
    if content.skipped_above:
        lines.append(f"（更早还有 {content.skipped_above} 条上文没有显示）")
    for entry in content.above:
        lines += ["", *_words(entry, "上文")]
    lines += ["", *_words(main, "帖子")]
    if content.more_below:
        lines += ["", f"（作者后面还接着发了 {content.more_below} 条，卡片没有显示）"]
    author = f"@{post.handle}" if post.handle else post.who
    return {
        "summary": f"{name}卡片 {author}：{said} {post.url}",
        "text": "\n".join(lines),
    }


def _safe_media_label(media: Media) -> str:
    """不含第三方未审 alt 文本的媒体描述，供写入历史记录。"""
    if media.kind == "photo":
        return "图片"
    label = "GIF 动图的封面" if media.kind == "gif" else "视频封面"
    if media.duration_s:
        label += f"，时长 {fmt_duration(round(media.duration_s))}"
    return label


def _words(entry: Entry, label: str) -> list[str]:
    post = entry.post
    lines = [" ".join(filter(None, (f"【{label}】{post.who}", post.when, *post.facts)))]
    if entry.withheld:
        lines.append(f"（{entry.withheld}，卡片没有显示它的内容）")
        return lines
    names = {
        "title": "标题",
        "article": "文章",
        "option": "投票选项",
        "note": "社区笔记",
    }
    for part in entry.parts:
        name = names.get(part.kind, "")
        votes = f"（{part.votes} 票）" if part.kind == "option" else ""
        lines.append(f"{name or '原文'}{votes}：{part.text}")
        if part.translation:
            lines.append(f"译文：{part.translation}")
    if entry.photos and not entry.photos_unreviewed:
        shown = "、".join(_safe_media_label(m) for m in entry.photos)
        more = f"（另有 {entry.more_photos} 项媒体未显示）" if entry.more_photos else ""
        lines.append(f"附件：{shown}{more}")
    elif entry.photos_unreviewed and entry.photos:
        lines.append(
            f"附件：含 {len(entry.post.media)} 项媒体（模型不支持看图，未显示）"
        )
    if post.counts:
        lines.append("数据：" + "，".join(f"{c.label} {c.shown}" for c in post.counts))
    if entry.quote is not None:
        lines += _words(entry.quote, "引用的帖子")
    elif post.quote_gone:
        lines.append(f"引用的帖子：{post.quote_gone}")
    return lines
