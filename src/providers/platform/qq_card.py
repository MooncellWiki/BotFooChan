"""解析 QQ 官方机器人下发的结构化卡片消息文本（``[卡片消息] ...``）。

QQ 官方机器人收到结构化卡片（``message_type = 3``，如小程序、图文 H5、图文卡片）时，
除了 ``ark_data`` 外，还会把卡片字段序列化进 ``content``，形如：

.. code-block:: text

    [卡片消息] 小程序
    摘要: [QQ小程序]热门微博
    source: 微博
    source_logo: https://open.gtimg.cn/open/app_icon/...png
    title: 热门微博
    preview: https://pubminishare-30161.picsz.qpic.cn/...

当前 ``nonebot-adapter-qq``（1.7.4）的模型未声明 ``ark_data``，入站时会被丢弃；
而 ``content`` 里的 ``source_logo`` / ``preview`` 是图片地址而非跳转网页，直接按纯文本
提取 URL 会把小图标当网页抓、也会在聊天记录截断时白白占掉配额。这里统一把卡片
字段拆开，区分跳转链接（``jump_url``）、封面图（``preview``）与展示文本。
"""

from dataclasses import dataclass
import re
from urllib.parse import urlparse

from nonebot_plugin_alconna.uniseg import Text, UniMessage

_CARD_HEADER = "[卡片消息]"
# 合并转发展开后会夹着多段「=== 消息 N ===」，不当成单张结构化卡片拆字段
_IGNORED_KINDS = frozenset({"合并转发消息"})
# 仅作 UI 装饰的图标类字段，既不当网页抓、也不当正文/封面图展示
_ICON_KEYS = frozenset({"source_logo", "tag_icon", "avatar"})
_URL_KEYS = frozenset({"jump_url", "preview", *_ICON_KEYS})
# 已知字段键名（对应 QQ 官方文档 ARKData.fields 及「摘要」）
_FIELD_LINE_RE = re.compile(r"^(摘要|[a-zA-Z][a-zA-Z0-9_]{0,31})\s*[:：]\s*(.*)$")
_KNOWN_KEYS = frozenset(
    {
        "摘要",
        "title",
        "desc",
        "source",
        "tag",
        "tags",
        "jump_url",
        "preview",
        "source_logo",
        "tag_icon",
        "nickname",
        "avatar",
        "address",
    }
)
_EXTRA_LABELS = {
    "nickname": "昵称",
    "address": "地址",
}
_PROMPT_PREFIXES = ("[QQ小程序]", "[小程序]", "[分享]", "[应用]")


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


def _prompt_is_redundant(prompt: str, title: str) -> bool:
    if not prompt or not title:
        return False
    cleaned = prompt.strip()
    if cleaned == title:
        return True
    for prefix in _PROMPT_PREFIXES:
        if cleaned.startswith(prefix) and cleaned.removeprefix(prefix).strip() == title:
            return True
    return False


@dataclass(frozen=True, slots=True)
class QQCard:
    """从 QQ 官方机器人 ``[卡片消息]`` 文本解析出的结构化字段"""

    kind: str
    """卡片中文类型名（如 ``小程序``、``图文H5``、``图文卡片``）"""
    prompt: str = ""
    """卡片摘要（``摘要`` 字段）"""
    title: str = ""
    """卡片标题（``title`` 字段）"""
    desc: str = ""
    """卡片描述（``desc`` 字段）"""
    source: str = ""
    """来源名称（``source`` 字段）"""
    tag: str = ""
    """来源标签（``tag`` / ``tags`` 字段）"""
    jump_url: str = ""
    """跳转链接（``jump_url`` 字段，仅保留合法 http/https URL）"""
    preview_url: str = ""
    """封面预览图 URL（``preview`` 字段，仅保留合法 http/https URL）"""
    extra: tuple[tuple[str, str], ...] = ()
    """其他保留下来的非图标字段"""

    def format_text(self, *, preview_placeholder: str = "") -> str:
        """拼成紧凑、无图标 URL 噪音的可读文本。

        Args:
            preview_placeholder: 当卡片含 ``preview_url`` 且已作为图片附上时，
                用来占位标注的文本（如 ``[封面图]`` 或 ``[图片 1]（卡片封面图）``）。
        """
        header = f"{_CARD_HEADER} {self.kind}" if self.kind else _CARD_HEADER
        lines = [header]
        if self.source:
            lines.append(f"来源: {self.source}")
        if self.tag and self.tag != self.source:
            lines.append(f"标签: {self.tag}")
        if self.title:
            lines.append(f"标题: {self.title}")
        if self.desc and self.desc != self.title:
            lines.append(f"描述: {self.desc}")
        if self.prompt and not _prompt_is_redundant(self.prompt, self.title):
            lines.append(f"摘要: {self.prompt}")
        for key, value in self.extra:
            label = _EXTRA_LABELS.get(key, key)
            lines.append(f"{label}: {value}")
        if self.jump_url:
            lines.append(f"链接: {self.jump_url}")
        if preview_placeholder:
            lines.append(preview_placeholder)
        return "\n".join(lines)


def parse_qq_card(text: str) -> QQCard | None:
    """解析官 Q 下发的 ``[卡片消息]`` 文本；不是卡片消息时返回 None。"""
    stripped = text.strip()
    if not stripped.startswith(_CARD_HEADER):
        return None

    lines = stripped.splitlines()
    first = lines[0].strip()
    rest_first = first.removeprefix(_CARD_HEADER).strip()
    if rest_first in _IGNORED_KINDS:
        return None

    # 卡片至少要带一行结构化字段，避免误把群友随口打的「[卡片消息] 哈哈」当真卡片
    if len(lines) < 2:
        return None

    fields: dict[str, str] = {}
    has_known_key = False
    last_key: str | None = None
    for line in lines[1:]:
        match = _FIELD_LINE_RE.match(line)
        if match:
            raw_key = match.group(1)
            norm_key = raw_key if raw_key == "摘要" else raw_key.lower()
            if norm_key in _KNOWN_KEYS:
                has_known_key = True
            fields[norm_key] = match.group(2).strip()
            last_key = norm_key
        elif last_key is not None and last_key not in _URL_KEYS and line.strip():
            # 多行标题或描述的续行（不拼接到 URL 字段上）
            fields[last_key] = f"{fields[last_key]}\n{line.strip()}".strip()

    if not has_known_key:
        return None

    tag = fields.get("tag") or fields.get("tags") or ""
    jump_url = _normalize_http_url(fields.get("jump_url", ""))
    preview_url = _normalize_http_url(fields.get("preview", ""))

    consumed = {
        "摘要",
        "title",
        "desc",
        "source",
        "tag",
        "tags",
        "jump_url",
        "preview",
        *_ICON_KEYS,
    }
    extra = tuple(
        (key, value) for key, value in fields.items() if key not in consumed and value
    )

    return QQCard(
        kind=rest_first,
        prompt=fields.get("摘要", ""),
        title=fields.get("title", ""),
        desc=fields.get("desc", ""),
        source=fields.get("source", ""),
        tag=tag,
        jump_url=jump_url,
        preview_url=preview_url,
        extra=extra,
    )


def extract_qq_card(msg: UniMessage) -> QQCard | None:
    """从一条 ``UniMessage`` 里识别官 Q 卡片消息（合并其文本段后解析）。"""
    text = "".join(seg.text for seg in msg if isinstance(seg, Text))
    return parse_qq_card(text)
