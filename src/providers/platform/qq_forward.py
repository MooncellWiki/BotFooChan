"""解析 QQ 官方机器人下发的合并转发消息文本（``[群聊的聊天记录]`` 等）。

QQ 官方机器人收到合并转发消息时，不会把内层图片放到顶层 ``attachments`` 或
``msg_elements``，而是把整个转发内容展平序列化进纯文本 ``content``，形如：

.. code-block:: text

    [群聊的聊天记录]
    === 消息 1 ===
    [发送者] Yun.
    [附件1] 类型:图片 文件名:B2FA...jpg 尺寸:641x800 大小:55.2KB URL:https://multimedia.nt.qq.com.cn/download?...

    === 消息 2 ===
    [消息内容] 小米宣发无敌了
    [发送者] Yun.

直接按纯文本处理有三个问题：
1. 内层图片链接混在纯文本里，不会被提取成 ``Image``，既无法后台落盘缓存（约 1 小时后
   ``rkey`` 失效），也无法交给视觉模型或 ``view_image``；
2. 单条 ``[附件N] ... URL:...`` 就超过 300 字，会瞬间挤爆聊天记录截断上限，连后面几条
   正文都被截没；
3. ``/zssm`` 会把图床/视频链接当普通网页做 ``HEAD`` 探测（QQ 图床对 ``HEAD`` 返 400），
   误丢进 Playwright。

这里统一把合并转发解析成结构化条目与有序图片附件列表，并按场景输出紧凑文本，
让聊天记录缓存、群聊引用、``view_image`` 和 ``/zssm`` 都能直接看到转发里的原图。
"""

from collections.abc import Callable
from dataclasses import dataclass
import re
from urllib.parse import parse_qs, urlparse

from nonebot_plugin_alconna.uniseg import (
    At,
    AtAll,
    Emoji,
    Image,
    Reply,
    Text,
    UniMessage,
)

from .qq_card import parse_qq_card

MAX_FORWARD_IMAGES = 16
"""单条合并转发最多提取/缓存的图片张数，避免几十张图的大合集刷爆缓存与带宽"""

_HEADER_CHATLOG_RE = re.compile(r"^\[[^\n\]]*聊天记录\]$")
_HEADER_CARD_FORWARD = "[卡片消息] 合并转发消息"
_TOP_MSG_SEP_RE = re.compile(r"^===\s*消息\s*\d+\s*===$")
_REL_HEADER = "[关联消息]"
_REL_ITEM_SEP_RE = re.compile(r"^---\s*第\d+条\s*---$")

_CONTENT_PREFIX = "[消息内容]"
_SENDER_PREFIX = "[发送者]"
_TYPE_PREFIX = "[消息类型]"
_ATTACHMENT_LINE_RE = re.compile(r"^\[附件\d+\]\s+类型:\s*(\S+)(?:\s+(.*))?$")
_FILENAME_RE = re.compile(r"文件名:\s*(.+?)(?=\s+(?:尺寸|大小|URL):|$)")
_URL_FIELD_RE = re.compile(r"(?:^|\s)URL:\s*(\S+)")
_EXCESS_NEWLINES_RE = re.compile(r"\n{3,}")
_MD5_STEM_RE = re.compile(r"^[0-9a-fA-F]{32}$")

_IMAGE_KINDS = frozenset({"图片", "动图"})
_COMPACT_QUOTE_LIMIT = 80


def _normalize_http_url(raw: str) -> str:
    url = raw.strip()
    if not url or any(ch.isspace() for ch in url):
        return ""
    if url.startswith("//"):
        url = f"https:{url}"
    parsed = urlparse(url)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return url
    return ""


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _strip_indent(line: str, indent: int) -> str:
    if indent <= 0:
        return line
    if len(line) >= indent and line[:indent] == " " * indent:
        return line[indent:]
    return line.lstrip(" ")


def _is_meaningful_filename(filename: str) -> bool:
    if not filename:
        return False
    stem = filename.rsplit(".", 1)[0]
    return not _MD5_STEM_RE.fullmatch(stem)


def qq_media_fileid(url: str) -> str:
    """提取 QQ 图床链接里的 ``fileid``。

    同一张图在不同事件里 ``rkey`` 会变，但 ``fileid`` 不变，用于命中历史图片缓存。
    """
    if not url:
        return ""
    try:
        values = parse_qs(urlparse(url).query).get("fileid")
        return values[0] if values else ""
    except Exception:
        return ""


@dataclass(frozen=True, slots=True)
class QQForwardAttachment:
    """合并转发子消息里的一条附件记录"""

    kind: str
    """附件中文类型（如 ``图片``、``动图``、``视频``、``文件``）"""
    filename: str = ""
    url: str = ""

    @property
    def is_image(self) -> bool:
        """是否可交给视觉模型处理的图片/动图附件"""
        return self.kind in _IMAGE_KINDS and bool(self.url)

    def format_non_image(self) -> str:
        """非图片附件的紧凑占位文本（剥离原始 CDN 链接与尺寸元信息）"""
        if _is_meaningful_filename(self.filename):
            return f"[{self.kind}: {self.filename}]"
        return f"[{self.kind}]"


@dataclass(frozen=True, slots=True)
class QQForwardEntry:
    """合并转发里的单条子消息（支持嵌套引用与多层合并转发）"""

    sender: str = ""
    content: str = ""
    message_type: str = ""
    attachments: tuple[QQForwardAttachment, ...] = ()
    related: tuple["QQForwardEntry", ...] = ()


@dataclass(frozen=True, slots=True)
class QQForward:
    """从 QQ 官方机器人合并转发文本解析出的结构化聊天记录"""

    title: str
    """标题行（如 ``[群聊的聊天记录]``、``[某人的聊天记录]``）"""
    entries: tuple[QQForwardEntry, ...]
    """顶层转发条目，按原顺序排列"""
    images: tuple[QQForwardAttachment, ...]
    """按出现顺序收集的全部图片/动图附件（含嵌套转发与引用中的图片）"""

    def format_text(
        self,
        *,
        compact: bool = False,
        max_images: int | None = None,
        start_index: int = 1,
        image_placeholder: Callable[[int, QQForwardAttachment], str] | None = None,
    ) -> str:
        """渲染成不含冗余 CDN URL 的可读文本。

        Args:
            compact: ``True`` 时压成单行，供 ``chat_history`` 缓冲使用；
                ``False`` 时保留清晰换行与缩进，供直接引用与 ``/zssm`` 使用。
            max_images: 最多给前几张图片分配编号（超出部分退回无编号 ``[图片]`` /
                ``[动图]``）；``None`` 表示全部编号。
            start_index: 首张图片的编号（从 1 开始）。
            image_placeholder: 自定义图片占位渲染函数，参数为 ``(全局序号, 附件)``，
                仅对未超 ``max_images`` 的图片调用。
        """
        counter = 0

        def next_image_marker(att: QQForwardAttachment) -> str:
            nonlocal counter
            counter += 1
            if max_images is not None and counter > max_images:
                return f"[{att.kind}]"
            idx = start_index + counter - 1
            if image_placeholder is not None:
                return image_placeholder(idx, att)
            return f"[图片 {idx}]"

        def render_attachments(entry: QQForwardEntry) -> list[str]:
            parts: list[str] = []
            for att in entry.attachments:
                if att.is_image:
                    parts.append(next_image_marker(att))
                else:
                    parts.append(att.format_non_image())
            return parts

        if compact:

            def render_compact(entry: QQForwardEntry) -> str:
                body_parts: list[str] = []
                if entry.content:
                    body_parts.append(" ".join(entry.content.split()))
                body_parts.extend(render_attachments(entry))
                body = " ".join(part for part in body_parts if part)

                rel_chunks: list[str] = []
                nested_chunks: list[str] = []
                for rel in entry.related:
                    rendered = render_compact(rel)
                    if not rendered:
                        continue
                    if rel.message_type == "引用消息":
                        if len(rendered) > _COMPACT_QUOTE_LIMIT:
                            rendered = f"{rendered[:_COMPACT_QUOTE_LIMIT].rstrip()}…"
                        rel_chunks.append(f"引用: {rendered}")
                    else:
                        nested_chunks.append(rendered)

                if rel_chunks:
                    quote_note = f"（{'；'.join(rel_chunks)}）"
                    body = f"{body}{quote_note}" if body else quote_note
                if nested_chunks:
                    nested_note = f"（{' | '.join(nested_chunks)}）"
                    body = f"{body}{nested_note}" if body else nested_note

                if not body:
                    return ""
                return f"{entry.sender}: {body}" if entry.sender else body

            items = [
                rendered
                for entry in self.entries
                if (rendered := render_compact(entry))
            ]
            return f"{self.title} {' | '.join(items)}" if items else self.title

        def render_multiline(entry: QQForwardEntry, depth: int = 0) -> list[str]:
            indent = "  " * depth
            att_parts = render_attachments(entry)
            att_str = " ".join(att_parts)

            content = entry.content.strip()
            if content and att_str:
                if "\n" in content:
                    body = f"{content}\n{att_str}"
                else:
                    body = f"{content} {att_str}"
            else:
                body = content or att_str

            lines: list[str] = []
            if body:
                body_lines = body.splitlines()
                first = (
                    f"{entry.sender}: {body_lines[0]}"
                    if entry.sender
                    else body_lines[0]
                )
                lines.append(f"{indent}{first}")
                for cont in body_lines[1:]:
                    lines.append(f"{indent}  {cont}" if cont else "")
            elif entry.sender and entry.related:
                lines.append(f"{indent}{entry.sender}:")

            for rel in entry.related:
                if rel.message_type == "引用消息":
                    rel_lines = render_multiline(rel, depth=0)
                    if rel_lines:
                        first_rel = rel_lines[0].strip()
                        lines.append(f"{indent}  ↳ 引用: {first_rel}")
                        for extra in rel_lines[1:]:
                            lines.append(
                                f"{indent}    {extra.strip()}" if extra.strip() else ""
                            )
                else:
                    lines.extend(render_multiline(rel, depth + 1))
            return lines

        out = [self.title]
        for entry in self.entries:
            out.extend(render_multiline(entry))
        return "\n".join(out)


def _parse_attachment_line(line: str) -> QQForwardAttachment | None:
    match = _ATTACHMENT_LINE_RE.match(line)
    if match is None:
        return None
    kind = match.group(1).strip()
    rest = match.group(2) or ""
    filename = ""
    if fn_match := _FILENAME_RE.search(rest):
        filename = fn_match.group(1).strip()
    url = ""
    if url_match := _URL_FIELD_RE.search(rest):
        url = _normalize_http_url(url_match.group(1))
    return QQForwardAttachment(kind=kind, filename=filename, url=url)


def _is_structural_field(stripped: str) -> bool:
    return (
        stripped == _REL_HEADER
        or stripped.startswith((_CONTENT_PREFIX, _SENDER_PREFIX, _TYPE_PREFIX))
        or _ATTACHMENT_LINE_RE.match(stripped) is not None
    )


def _parse_entry(lines: list[str], base_indent: int) -> QQForwardEntry:
    # 先在当前缩进层级找到 [关联消息]，切分出自身字段与嵌套关联条目
    rel_idx: int | None = None
    for idx, line in enumerate(lines):
        if line.strip() == _REL_HEADER and _indent_of(line) == base_indent:
            rel_idx = idx
            break

    own_lines = lines if rel_idx is None else lines[:rel_idx]
    rel_lines = [] if rel_idx is None else lines[rel_idx + 1 :]

    content_chunks: list[str] = []
    in_content = False
    sender = ""
    message_type = ""
    attachments: list[QQForwardAttachment] = []

    for raw in own_lines:
        line = _strip_indent(raw, base_indent)
        stripped = line.strip()

        if line.startswith(_CONTENT_PREFIX):
            in_content = True
            value = line.removeprefix(_CONTENT_PREFIX)
            if value.startswith(" "):
                value = value[1:]
            content_chunks.append(value)
            continue

        if line.startswith(_SENDER_PREFIX):
            in_content = False
            sender = line.removeprefix(_SENDER_PREFIX).strip()
            continue

        if line.startswith(_TYPE_PREFIX):
            in_content = False
            message_type = line.removeprefix(_TYPE_PREFIX).strip()
            continue

        if (att := _parse_attachment_line(line)) is not None:
            in_content = False
            attachments.append(att)
            continue

        if in_content:
            content_chunks.append(line)
        elif stripped and not _is_structural_field(stripped):
            content_chunks.append(line)

    # QQ 转发里部分消息带 \r 换行符，统一规整为 \n 并折叠多余空行
    raw_content = "\n".join(content_chunks).replace("\r\n", "\n").replace("\r", "\n")
    content = _EXCESS_NEWLINES_RE.sub("\n\n", raw_content).strip()

    # 若子消息本身是一张官 Q 结构化卡片，顺便清理掉图标 URL 并抽出封面图
    if content and (card := parse_qq_card(content)) is not None:
        content = card.format_text()
        if card.preview_url:
            attachments.append(QQForwardAttachment(kind="图片", url=card.preview_url))

    related: list[QQForwardEntry] = []
    if rel_lines:
        chunks: list[list[str]] = []
        current: list[str] | None = None
        for line in rel_lines:
            if (
                _indent_of(line) == base_indent
                and _REL_ITEM_SEP_RE.fullmatch(line.strip()) is not None
            ):
                if current is not None:
                    chunks.append(current)
                current = []
            elif current is not None:
                current.append(line)
        if current is not None:
            chunks.append(current)

        for chunk in chunks:
            child_indent = next(
                (_indent_of(line) for line in chunk if line.strip()),
                base_indent + 4,
            )
            entry = _parse_entry(chunk, child_indent)
            if entry.sender or entry.content or entry.attachments or entry.related:
                related.append(entry)

    return QQForwardEntry(
        sender=sender,
        content=content,
        message_type=message_type,
        attachments=tuple(attachments),
        related=tuple(related),
    )


def _collect_images(entries: tuple[QQForwardEntry, ...]) -> list[QQForwardAttachment]:
    collected: list[QQForwardAttachment] = []
    for entry in entries:
        for att in entry.attachments:
            if att.is_image:
                collected.append(att)
        if entry.related:
            collected.extend(_collect_images(entry.related))
    return collected


def is_qq_forward_header(text: str) -> bool:
    """判断文本是否以官 Q 合并转发标题开头（兼容原始文本与压缩后的历史文本）。"""
    stripped = text.lstrip()
    if not stripped:
        return False
    if stripped.startswith(_HEADER_CARD_FORWARD):
        return True
    if not stripped.startswith("["):
        return False
    end = stripped.find("]")
    if end <= 0 or "\n" in stripped[:end]:
        return False
    return _HEADER_CHATLOG_RE.fullmatch(stripped[: end + 1]) is not None


def _is_forward_header(line: str) -> bool:
    return (
        line == _HEADER_CARD_FORWARD or _HEADER_CHATLOG_RE.fullmatch(line) is not None
    )


def parse_qq_forward(text: str) -> QQForward | None:
    """解析官 Q 下发的合并转发消息文本；不是合并转发时返回 ``None``。"""
    normalized = text.replace("\r\n", "\n")
    lines = normalized.split("\n")

    first_idx = next((i for i, line in enumerate(lines) if line.strip()), None)
    if first_idx is None:
        return None
    header = lines[first_idx].strip()
    if not _is_forward_header(header):
        return None

    chunks: list[list[str]] = []
    current: list[str] | None = None
    for line in lines[first_idx + 1 :]:
        if (
            _indent_of(line) == 0
            and _TOP_MSG_SEP_RE.fullmatch(line.strip()) is not None
        ):
            if current is not None:
                chunks.append(current)
            current = []
        elif current is not None:
            current.append(line)
        elif line.strip():
            # 标题后第一条非空内容不是「=== 消息 N ===」，不当合并转发处理
            return None

    if current is not None:
        chunks.append(current)
    if not chunks:
        return None

    entries = tuple(
        entry
        for chunk in chunks
        if (entry := _parse_entry(chunk, 0))
        and (entry.sender or entry.content or entry.attachments or entry.related)
    )
    if not entries:
        return None

    return QQForward(
        title=header,
        entries=entries,
        images=tuple(_collect_images(entries)),
    )


def _message_text_for_forward(msg: UniMessage) -> str:
    """拼出用于识别合并转发的文本（保留段间内联表情/@，跳过图片与引用段）。"""
    parts: list[str] = []
    for seg in msg:
        if isinstance(seg, Text):
            parts.append(seg.text)
        elif isinstance(seg, Emoji):
            parts.append(seg.name or "[表情]")
        elif isinstance(seg, At):
            parts.append(f"@{seg.display or seg.target}")
        elif isinstance(seg, AtAll):
            parts.append("@全体成员")
        elif isinstance(seg, Image | Reply):
            continue
    return "".join(parts)


def extract_qq_forward(msg: UniMessage) -> QQForward | None:
    """从一条 ``UniMessage`` 里识别官 Q 合并转发消息。"""
    return parse_qq_forward(_message_text_for_forward(msg))
