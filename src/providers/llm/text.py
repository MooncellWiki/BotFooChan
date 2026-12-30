"""纯文本回复清理、结构检测与自然切分工具（参考 OpenClaw 与 YggdrasilBot）。

聊天与后台调研结果默认以可复制的纯文本发出，而不是动辄整段转图：
- :func:`strip_markdown` 去掉 Markdown 装饰符（标题、粗斜体、反引号、链接语法等），
  同时在修饰符替换之前保护代码块、行内代码与 URL，避免破坏 ``__init__``、
  ``*args``、Wikitext 或带特殊符号的链接，并消除 ``(domain (URL))`` 双层括号；
- :func:`has_markdown_table` / :func:`has_display_math` 只在代码块之外检测真正不适合
  纯文本阅读的排版结构，避免把 Wikitext 模板里的 ``|`` 误判成表格；
- :func:`split_long_text` 委托给 :mod:`src.providers.platform.chunking`，按段落 →
  换行 → 句末标点切分，并保护 URL 与原子结构不被拦腰劈断。
"""

import re
from urllib.parse import urlparse

from src.providers.llm.citations import strip_tracking_utm
from src.providers.platform.chunking import chunk_plain_text

_FENCE_LINE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})([^\n]*)$")
_TABLE_SEP = re.compile(
    r"^[ \t]*\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)+\|?[ \t]*$"
)

# 仅在 strip_markdown 内部使用：先暂存代码块、行内代码、链接与裸 URL，
# 避免粗体/斜体/删除线规则破坏代码内容或 URL 内部字符
_MD_CODE_BLOCK = re.compile(
    r"(?:```|~~~)[a-zA-Z0-9_+-]*[ \t]*\n?(.*?)(?:```|~~~|\Z)", re.DOTALL
)
_MD_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_MD_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+", re.MULTILINE)
_MD_BLOCKQUOTE = re.compile(r"^[ \t]*>[ \t]?", re.MULTILINE)
_MD_HR = re.compile(r"^[ \t]*(?:[-*_][ \t]*){3,}$", re.MULTILINE)
# 刻意不处理 ``__x__``：模型加粗几乎总用 ``**``，正文里的 ``__`` 更常见于 Python dunder
_MD_BOLD = re.compile(r"\*\*(?!\s)(.+?)(?<!\s)\*\*")
_MD_ITALIC = re.compile(r"(?<![*\w])\*(?![\s*])(.+?)(?<![\s*])\*(?!\*)")
_MD_STRIKE = re.compile(r"~~(?!\s)(.+?)(?<!\s)~~")
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\((https?://(?:[^()\s]+|\([^()\s]*\))+)\)")
# 支持括号包裹的 Markdown 链接（如 OpenAI 引用的 ([domain](url))），避免展开成双层括号
_MD_PAREN_LINK = re.compile(
    r"([(（])\s*\[([^\]]+)\]\((https?://(?:[^()\s]+|\([^()\s]*\))+)\)\s*([)）])"
)
_MD_LINK_CLEAN = re.compile(r"\[([^\]]+)\]\((https?://(?:[^()\s]+|\([^()\s]*\))+)\)")
_BARE_URL = re.compile(r"https?://[^\s<>\"'）)】》」』]+")
_MD_BULLET = re.compile(r"^([ \t]*)[*+][ \t]+", re.MULTILINE)
_CODE_SLOT = re.compile(r"\x00(\d+)\x00")
_MULTI_BLANK = re.compile(r"\n{3,}")

_DISPLAY_MATH_DOLLAR = re.compile(r"\$\$[^\n]*\S.*?\$\$", re.DOTALL)
_DISPLAY_MATH_BRACKET = re.compile(r"\\\[.*?\S.*?\\\]", re.DOTALL)

_URL_RE = re.compile(r"https?://([A-Za-z0-9.-]+)(/[^\s)）】》>\"']*)?")


def _strip_fenced_blocks(text: str) -> str:
    """剔除围栏代码块后的正文，供表格/公式检测使用，避免把示例代码误判成排版结构。"""
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        if not fence_char:
            if m := _FENCE_LINE.match(line):
                marker = m.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            out.append(line)
        else:
            stripped = line.lstrip(" \t")
            if (
                stripped.startswith(fence_char * fence_len)
                and stripped.strip(fence_char + " \t") == ""
            ):
                fence_char = ""
                fence_len = 0
    return "\n".join(out)


def is_table_separator(line: str) -> bool:
    """判断一行是否是 GFM 表格的表头分隔线（如 ``| --- | :---: |``）。"""
    return _TABLE_SEP.match(line) is not None


def has_markdown_table(text: str) -> bool:
    """正文（不含围栏代码块）里是否出现真正的 GFM Markdown 表格。"""
    lines = _strip_fenced_blocks(text).splitlines()
    for i in range(len(lines) - 1):
        if "|" in lines[i] and is_table_separator(lines[i + 1]):
            return True
    return False


def has_display_math(text: str) -> bool:
    """正文（不含围栏代码块）里是否出现块级 LaTeX 公式（``$$`` 或 ``\\[``）。"""
    prose = _strip_fenced_blocks(text)
    return (
        _DISPLAY_MATH_DOLLAR.search(prose) is not None
        or _DISPLAY_MATH_BRACKET.search(prose) is not None
    )


def _is_redundant_link_label(label: str, url: str) -> bool:
    """判断链接标签是否就是 URL 本身或其域名（避免展开成 ``domain (https://domain/...)``）。"""
    clean_label = label.strip()
    if not clean_label or clean_label == url:
        return True
    site = urlparse(url).netloc.removeprefix("www.").lower()
    lowered = clean_label.lower().removeprefix("www.")
    return bool(site and (lowered == site or lowered.startswith(f"{site}/")))


def strip_markdown(text: str) -> str:
    """把 Markdown 修饰清理成自然可读、易复制的纯文本，代码与 URL 原文受保护。"""
    if not text:
        return ""
    stashed: list[str] = []

    def _stash(value: str) -> str:
        stashed.append(value)
        return f"\x00{len(stashed) - 1}\x00"

    def _stash_block(m: re.Match[str]) -> str:
        return _stash(m.group(1).strip("\r\n"))

    def _stash_inline(m: re.Match[str]) -> str:
        return _stash(m.group(1))

    def _replace_paren_link(m: re.Match[str]) -> str:
        open_p, label, raw_url, close_p = (
            m.group(1),
            m.group(2).strip(),
            m.group(3).strip(),
            m.group(4),
        )
        # 仅当左右括号配对时消除双层括号
        if (open_p == "(" and close_p != ")") or (open_p == "（" and close_p != "）"):
            return m.group(0)
        url = strip_tracking_utm(raw_url)
        if _is_redundant_link_label(label, url):
            return _stash(f"{open_p}{url}{close_p}")
        return _stash(f"{open_p}{label}: {url}{close_p}")

    def _replace_link(m: re.Match[str]) -> str:
        label = m.group(1).strip()
        url = strip_tracking_utm(m.group(2).strip())
        if _is_redundant_link_label(label, url):
            return _stash(url)
        return _stash(f"{label} ({url})")

    def _stash_bare_url(m: re.Match[str]) -> str:
        raw = m.group(0)
        # 仅保护 URL 本身，把末尾误带入的中文/英文标点与未配对括号放回正文
        end = len(raw)
        while end > 0:
            ch = raw[end - 1]
            if ch in ".,!?;:。，！？；：、":
                end -= 1
                continue
            sub = raw[:end]
            if ch == ")" and sub.count(")") > sub.count("("):
                end -= 1
                continue
            if ch == "]" and sub.count("]") > sub.count("["):
                end -= 1
                continue
            break
        url_part = strip_tracking_utm(raw[:end])
        tail = raw[end:]
        return _stash(url_part) + tail

    cleaned = text.replace("\x00", "")
    # 1. 先保护代码块与行内代码
    cleaned = _MD_CODE_BLOCK.sub(_stash_block, cleaned)
    cleaned = _MD_INLINE_CODE.sub(_stash_inline, cleaned)
    # 2. 在粗体/斜体/删除线之前处理图片、Markdown 链接与裸 URL，防止破坏 URL 字符
    cleaned = _MD_IMAGE.sub(lambda m: m.group(1).strip(), cleaned)
    cleaned = _MD_PAREN_LINK.sub(_replace_paren_link, cleaned)
    cleaned = _MD_LINK_CLEAN.sub(_replace_link, cleaned)
    cleaned = _BARE_URL.sub(_stash_bare_url, cleaned)
    # 3. 清理普通 Markdown 装饰符
    cleaned = _MD_HEADING.sub("", cleaned)
    cleaned = _MD_BLOCKQUOTE.sub("", cleaned)
    cleaned = _MD_HR.sub("", cleaned)
    cleaned = _MD_BOLD.sub(r"\1", cleaned)
    cleaned = _MD_ITALIC.sub(r"\1", cleaned)
    cleaned = _MD_STRIKE.sub(r"\1", cleaned)
    cleaned = _MD_BULLET.sub(r"\1- ", cleaned)
    # 4. 还原暂存的代码与链接
    cleaned = _CODE_SLOT.sub(lambda m: stashed[int(m.group(1))], cleaned)
    cleaned = _MULTI_BLANK.sub("\n\n", cleaned)
    return cleaned.strip()


def split_long_text(
    text: str,
    limit: int,
    *,
    hard_limit: int | None = None,
    allow_atomic_overflow: bool = True,
) -> list[str]:
    """把超长纯文本按段落 → 换行 → 句末标点安全切分，并保护 URL 不被拆断。"""
    return chunk_plain_text(
        text,
        soft_limit=limit,
        hard_limit=hard_limit,
        allow_atomic_overflow=allow_atomic_overflow,
    )


def defang_urls(text: str) -> str:
    """把 ``https://example.com/a`` 改写为无协议头、点号替换为中点的可读文本。

    仅作为 QQ 官方机器人拒绝外链文本且关闭图片渲染时的最后降级手段。
    """

    def _replace(m: re.Match[str]) -> str:
        host = m.group(1).replace(".", "·")
        path = m.group(2) or ""
        return f"{host}{path}"

    return _URL_RE.sub(_replace, text)
