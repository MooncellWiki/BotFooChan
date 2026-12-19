"""纯文本回复清理、结构检测与自然切分工具（参考 YggdrasilBot ``delivery/forward.py``）。

聊天与后台调研结果默认以可复制的纯文本发出，而不是动辄整段转图：
- :func:`strip_markdown` 去掉 Markdown 装饰符（标题、粗斜体、反引号、链接语法等），
  同时原样保护代码块与行内代码里的内容（如 ``__init__``、``*args``、Wikitext）；
- :func:`has_markdown_table` / :func:`has_display_math` 只在代码块之外检测真正不适合
  纯文本阅读的排版结构，避免把 Wikitext 模板里的 ``|`` 误判成表格；
- :func:`split_long_text` 按段落 → 换行 → 句末标点切分超长单段。
"""

import re

_FENCE_LINE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})([^\n]*)$")
_TABLE_SEP = re.compile(
    r"^[ \t]*\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)+\|?[ \t]*$"
)

# 仅在 strip_markdown 内部使用：先把代码块/行内代码暂存，避免粗斜体等规则破坏代码内容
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
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_MD_BULLET = re.compile(r"^([ \t]*)[*+][ \t]+", re.MULTILINE)
_CODE_SLOT = re.compile(r"\x00(\d+)\x00")
_MULTI_BLANK = re.compile(r"\n{3,}")

_DISPLAY_MATH_DOLLAR = re.compile(r"\$\$[^\n]*\S.*?\$\$", re.DOTALL)
_DISPLAY_MATH_BRACKET = re.compile(r"\\\[.*?\S.*?\\\]", re.DOTALL)

_URL_RE = re.compile(r"https?://([A-Za-z0-9.-]+)(/[^\s)）】》>\"']*)?")
_SENTENCE_BREAKS = ("。", "！", "？", "；", "\n", ". ", "! ", "? ", "; ")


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


def strip_markdown(text: str) -> str:
    """把 Markdown 修饰清理成自然可读、易复制的纯文本，代码块与行内代码原文保留。"""
    if not text:
        return ""
    stashed: list[str] = []

    def _stash_block(m: re.Match[str]) -> str:
        body = m.group(1).strip("\r\n")
        stashed.append(body)
        return f"\x00{len(stashed) - 1}\x00"

    def _stash_inline(m: re.Match[str]) -> str:
        stashed.append(m.group(1))
        return f"\x00{len(stashed) - 1}\x00"

    def _replace_link(m: re.Match[str]) -> str:
        label, url = m.group(1).strip(), m.group(2).strip()
        if not label or label == url:
            return url
        return f"{label} ({url})"

    cleaned = text.replace("\x00", "")
    cleaned = _MD_CODE_BLOCK.sub(_stash_block, cleaned)
    cleaned = _MD_INLINE_CODE.sub(_stash_inline, cleaned)
    cleaned = _MD_IMAGE.sub(lambda m: m.group(1).strip(), cleaned)
    cleaned = _MD_HEADING.sub("", cleaned)
    cleaned = _MD_BLOCKQUOTE.sub("", cleaned)
    cleaned = _MD_HR.sub("", cleaned)
    cleaned = _MD_BOLD.sub(r"\1", cleaned)
    cleaned = _MD_ITALIC.sub(r"\1", cleaned)
    cleaned = _MD_STRIKE.sub(r"\1", cleaned)
    cleaned = _MD_LINK.sub(_replace_link, cleaned)
    cleaned = _MD_BULLET.sub(r"\1- ", cleaned)
    cleaned = _CODE_SLOT.sub(lambda m: stashed[int(m.group(1))], cleaned)
    cleaned = _MULTI_BLANK.sub("\n\n", cleaned)
    return cleaned.strip()


def _find_cut(text: str, limit: int) -> int:
    """在 ``limit`` 范围内尽量找换行或句末标点切分，找不到再硬切。"""
    min_pos = limit // 2
    best = -1
    for sep in _SENTENCE_BREAKS:
        idx = text.rfind(sep, min_pos, limit)
        if idx != -1:
            end = idx + len(sep)
            if end > best:
                best = end
    return best if best > min_pos else limit


def split_long_text(text: str, limit: int) -> list[str]:
    """把超长纯文本按段落 → 换行 → 句末标点切分成不超过 ``limit`` 字的若干段。"""
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current = ""
    for para in re.split(r"(\n[ \t]*\n)", text):
        if len(current) + len(para) <= limit:
            current += para
            continue
        if current.strip():
            chunks.append(current.strip())
            current = ""
        part = para.lstrip("\n")
        while len(part) > limit:
            cut = _find_cut(part, limit)
            piece = part[:cut].strip()
            if piece:
                chunks.append(piece)
            part = part[cut:].lstrip()
        current = part
    if current.strip():
        chunks.append(current.strip())
    return [c for c in chunks if c]


def defang_urls(text: str) -> str:
    """把 ``https://example.com/a`` 改写为无协议头、点号替换为中点的可读文本。

    仅作为 QQ 官方机器人拒绝外链文本且关闭图片渲染时的最后降级手段。
    """

    def _replace(m: re.Match[str]) -> str:
        host = m.group(1).replace(".", "·")
        path = m.group(2) or ""
        return f"{host}{path}"

    return _URL_RE.sub(_replace, text)
