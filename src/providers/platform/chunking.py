"""参考 OpenClaw 分层思路的通用安全文本/代码切分器。

设计原则（与聊天发送层、Discord 长消息兜底层共享）：
1. **软上限与硬上限分离**：
   - ``soft_limit`` 是单条消息的阅读目标（如 350 字），允许被完整 URL、
     完整句子或代码行适度突破；
   - ``hard_limit`` 是平台真实发送上限（如 Discord 1900 字符），除非单个不可拆
     原子本身超过 ``hard_limit`` 且允许透传，否则绝不越界；
2. **原子保护区间（Protected Spans）**：
   - 完整 HTTP(S) URL（含平衡括号的 Wiki URL、可选紧邻外层括号）、Markdown 链接、
     行内代码一律视作不可拆原子，任何切点不得落入其内部；
3. **分层边界优先级**：
   - 空行 ``\\n\\n`` > 单换行 ``\\n`` > 句末标点（含紧随闭合引号）> 分号 > 逗号 >
     空白 > 原子区间边界 > Unicode 字素安全边界；
4. **代码块缩进保真**：
   - :func:`chunk_code_block` 严格按行切分，严禁对子块执行 ``lstrip()``，
     确保 Python / Shell / Wikitext 的缩进与空行完整可复制。
"""

from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Literal
import unicodedata

SpanKind = Literal["url", "markdown_link", "inline_code"]

_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_MD_LINK_RE = re.compile(r"\[[^\]\n]+\]\(https?://(?:[^()\s]+|\([^()\s]*\))+\)")
_BARE_URL_RE = re.compile(r"https?://[^\s<>\"'）)】》」』]+")

_CLOSING_FOLLOWERS = frozenset("”’」』）)]》】\"'")
_SENTENCE_CN_BREAKS = ("。", "！", "？")
_SENTENCE_EN_BREAKS = (". ", "! ", "? ")
_STRONG_CLAUSE_BREAKS = ("；", "; ")
_WEAK_CLAUSE_BREAKS = ("，", "、", ", ")
_OPEN_TO_CLOSE_PAREN = {"(": ")", "（": "）"}

# 允许微幅超出 soft_limit 吸收极短尾部或极短前缀（如「原文：\n」），避免产生碎片消息
_ORPHAN_OVERFLOW_RATIO = 1.15
_TINY_PREFIX_BEFORE_SPAN = 36


@dataclass(frozen=True)
class ProtectedSpan:
    """文本中不允许从中间切断的原子区间 ``[start, end)``。"""

    start: int
    end: int
    kind: SpanKind


def _trim_bare_url_end(text: str, start: int, end: int) -> int:
    """把裸 URL 末尾误吞的标点或未配对右括号裁掉，保留平衡括号（如 Wikipedia）。"""
    while end > start:
        ch = text[end - 1]
        if ch in ".,!?;:。，！？；：、":
            end -= 1
            continue
        sub = text[start:end]
        if ch == ")" and sub.count(")") > sub.count("("):
            end -= 1
            continue
        if ch == "]" and sub.count("]") > sub.count("["):
            end -= 1
            continue
        break
    return end


def _expand_tight_parens(text: str, start: int, end: int) -> tuple[int, int]:
    """若 URL 紧被一对括号包着（如 ``(https://...)``），把括号并入同一保护区间。

    避免切在 ``(`` 和 ``https://`` 之间导致上一条结尾留下孤立左括号。
    """
    if start > 0 and end < len(text):
        closing = _OPEN_TO_CLOSE_PAREN.get(text[start - 1])
        if closing is not None and text[end] == closing:
            return start - 1, end + 1
    return start, end


def find_protected_spans(text: str) -> list[ProtectedSpan]:
    """扫描并合并文本中的原子不可拆区间，按起始位置升序返回。"""
    raw: list[ProtectedSpan] = []

    for m in _INLINE_CODE_RE.finditer(text):
        raw.append(ProtectedSpan(m.start(), m.end(), "inline_code"))

    for m in _MD_LINK_RE.finditer(text):
        s, e = _expand_tight_parens(text, m.start(), m.end())
        raw.append(ProtectedSpan(s, e, "markdown_link"))

    for m in _BARE_URL_RE.finditer(text):
        end = _trim_bare_url_end(text, m.start(), m.end())
        if end > m.start():
            s, e = _expand_tight_parens(text, m.start(), end)
            raw.append(ProtectedSpan(s, e, "url"))

    if not raw:
        return []

    raw.sort(key=lambda sp: (sp.start, -(sp.end - sp.start)))
    merged: list[ProtectedSpan] = []
    for sp in raw:
        if merged and sp.start < merged[-1].end:
            prev = merged[-1]
            if sp.end > prev.end:
                # 保留更高优先级的种类（url / markdown_link）
                kind = "url" if "url" in (prev.kind, sp.kind) else prev.kind
                merged[-1] = ProtectedSpan(prev.start, sp.end, kind)
        else:
            merged.append(sp)
    return merged


def _span_containing(pos: int, spans: Sequence[ProtectedSpan]) -> ProtectedSpan | None:
    """如果 ``pos`` 严格落在某个保护区间内部（``start < pos < end``），返回该区间。"""
    for sp in spans:
        if sp.start >= pos:
            break
        if sp.start < pos < sp.end:
            return sp
    return None


def _is_legal_cut(pos: int, spans: Sequence[ProtectedSpan]) -> bool:
    return _span_containing(pos, spans) is None


def _is_combining_or_joiner(ch: str) -> bool:
    code = ord(ch)
    if ch in ("\u200d", "\ufe0e", "\ufe0f"):
        return True
    if 0x1F3FB <= code <= 0x1F3FF:
        return True
    return unicodedata.category(ch) in ("Mn", "Mc", "Me")


def _safe_grapheme_cut(text: str, start: int, pos: int) -> int:
    """兜底硬切时避免劈断 ``\\r\\n``、组合音标或 ZWJ Emoji 字素。"""
    if pos <= start or pos >= len(text):
        return pos
    # 不拆开 \r\n
    if text[pos - 1] == "\r" and text[pos] == "\n":
        pos -= 1
    # 回退跳过紧随在切点后的组合字符 / 肤色修饰 / ZWJ
    while pos > start and _is_combining_or_joiner(text[pos]):
        pos -= 1
    # 如果回退完刚好停在 ZWJ 后面（把连接符留在了前一段），再退一步
    while pos > start and text[pos - 1] == "\u200d":
        pos -= 1
    return pos if pos > start else min(start + 1, len(text))


def _advance_closing_followers(
    text: str, pos: int, limit: int, spans: Sequence[ProtectedSpan]
) -> int:
    """句末标点后紧跟的闭合引号/括号（如 ``。」``）一并留在前一段。"""
    while pos < limit and text[pos] in _CLOSING_FOLLOWERS:
        if not _is_legal_cut(pos + 1, spans):
            break
        pos += 1
    return pos


def _find_best_boundary(
    text: str,
    start: int,
    low: int,
    high: int,
    spans: Sequence[ProtectedSpan],
) -> int:
    """在 ``[low, high]`` 范围内按 OpenClaw 分层优先级倒找最合适的合法切点。

    找不到时返回 ``-1``。
    """
    if high <= low:
        return -1

    # 层级 1：空行（段落边界）
    pos = high
    while True:
        idx = text.rfind("\n\n", max(start, low - 2), pos)
        if idx == -1:
            break
        cut = idx + 2
        if low <= cut <= high and _is_legal_cut(cut, spans):
            return cut
        pos = idx

    # 层级 2：单换行
    pos = high
    while True:
        idx = text.rfind("\n", max(start, low - 1), pos)
        if idx == -1:
            break
        cut = idx + 1
        if low <= cut <= high and _is_legal_cut(cut, spans):
            return cut
        pos = idx

    # 层级 3：句末标点（中文句号优先吸收闭合引号，英文句末带空格）
    best_sentence = -1
    for sep in (*_SENTENCE_CN_BREAKS, *_SENTENCE_EN_BREAKS):
        pos = high
        while True:
            idx = text.rfind(sep, max(start, low - len(sep)), pos)
            if idx == -1:
                break
            cut = idx + len(sep)
            if sep in _SENTENCE_CN_BREAKS:
                cut = _advance_closing_followers(text, cut, high, spans)
            if low <= cut <= high and _is_legal_cut(cut, spans):
                best_sentence = max(best_sentence, cut)
                break
            pos = idx
    if best_sentence != -1:
        return best_sentence

    # 层级 4：分号
    best_strong = -1
    for sep in _STRONG_CLAUSE_BREAKS:
        pos = high
        while True:
            idx = text.rfind(sep, max(start, low - len(sep)), pos)
            if idx == -1:
                break
            cut = idx + len(sep)
            if low <= cut <= high and _is_legal_cut(cut, spans):
                best_strong = max(best_strong, cut)
                break
            pos = idx
    if best_strong != -1:
        return best_strong

    # 层级 5：逗号 / 顿号
    best_weak = -1
    for sep in _WEAK_CLAUSE_BREAKS:
        pos = high
        while True:
            idx = text.rfind(sep, max(start, low - len(sep)), pos)
            if idx == -1:
                break
            cut = idx + len(sep)
            if low <= cut <= high and _is_legal_cut(cut, spans):
                best_weak = max(best_weak, cut)
                break
            pos = idx
    if best_weak != -1:
        return best_weak

    # 层级 6：空白（词边界）
    for ch in (" ", "\t"):
        pos = high
        while True:
            idx = text.rfind(ch, max(start, low - 1), pos)
            if idx == -1:
                break
            cut = idx + 1
            if low <= cut <= high and _is_legal_cut(cut, spans):
                return cut
            pos = idx

    return -1


def _find_next_boundary(
    text: str,
    start: int,
    low: int,
    high: int,
    spans: Sequence[ProtectedSpan],
) -> int:
    """在 ``[low, high]`` 内正向寻找第一个合法自然边界（用于 soft~hard 缓冲区间）。"""
    if high <= low:
        return -1

    candidates: list[int] = []
    for sep in (
        "\n\n",
        "\n",
        *_SENTENCE_CN_BREAKS,
        *_SENTENCE_EN_BREAKS,
        *_STRONG_CLAUSE_BREAKS,
        *_WEAK_CLAUSE_BREAKS,
        " ",
    ):
        idx = text.find(sep, low, high)
        if idx != -1:
            cut = idx + len(sep)
            if sep in _SENTENCE_CN_BREAKS:
                cut = _advance_closing_followers(text, cut, high, spans)
            if start < cut <= high and _is_legal_cut(cut, spans):
                candidates.append(cut)
    return min(candidates) if candidates else -1


def chunk_plain_text(
    text: str,
    *,
    soft_limit: int,
    hard_limit: int | None = None,
    allow_atomic_overflow: bool = True,
) -> list[str]:
    """按 OpenClaw 分层策略切分纯文本，绝不劈断 URL / 行内代码 / 链接。

    Args:
        text: 待切分的纯文本。
        soft_limit: 单条阅读目标字数（如 350）。
        hard_limit: 平台单条硬上限（默认 ``max(soft_limit * 4, 2000)``）。
        allow_atomic_overflow: 单个不可拆原子（如极端超长 URL）自身超过
            ``hard_limit`` 时是否保持完整（True：聊天分段层保完整；False：Discord
            等平台底层硬拦截前必须严格不超 ``hard_limit``）。
    """
    text = text.strip()
    if not text:
        return []

    soft = max(1, soft_limit)
    hard = max(soft, hard_limit if hard_limit is not None else max(soft * 4, 2000))
    if len(text) <= soft:
        return [text]

    spans = find_protected_spans(text)
    chunks: list[str] = []
    n = len(text)
    start = 0

    while start < n:
        while start < n and text[start] in " \t\r\n":
            start += 1
        if start >= n:
            break

        remaining = n - start
        if remaining <= soft:
            tail = text[start:].strip()
            if tail:
                chunks.append(tail)
            break

        # 剩余长度仅比 soft_limit 稍长（<= 15%）且不超过硬上限时，若不存在自然段落分隔，
        # 优先整段发出，避免切出十几个字的零碎尾巴
        soft_end = min(n, start + soft)
        hard_end = min(n, start + hard)
        if remaining <= min(hard, int(soft * _ORPHAN_OVERFLOW_RATIO)):
            para_cut = text.rfind("\n\n", start + soft // 3, soft_end)
            if para_cut == -1:
                tail = text[start:].strip()
                if tail:
                    chunks.append(tail)
                break

        straddling = _span_containing(soft_end, spans)
        cut = -1

        if straddling is not None:
            prefix_len = straddling.start - start
            span_end = straddling.end
            # 若开头极短前缀（如「原文：\n」或 URL 本身就在开头）后面就是超长保护原子，
            # 允许突破 soft_limit 把整条原子完整发出
            if prefix_len <= _TINY_PREFIX_BEFORE_SPAN:
                if span_end <= hard_end or allow_atomic_overflow:
                    cut = span_end
                    # 顺手吸收紧随 URL 之后的换行或闭合标点（不超过硬上限）
                    cut = _advance_closing_followers(
                        text, cut, max(cut, hard_end), spans
                    )
                    if cut < n and text[cut] == "\n":
                        cut += 1
                else:
                    # 极端情况：平台硬限且单个原子 > hard_limit，只能按硬限保字素切
                    cut = _safe_grapheme_cut(text, start, hard_end)
            else:
                # 保护区间前有足够正文（例如 57 字结论 + 375 字 URL）：
                # 优先在保护区间之前的自然边界断开，找不到就直接切在保护区间起点前
                before_cut = _find_best_boundary(
                    text, start, start + 1, straddling.start, spans
                )
                cut = before_cut if before_cut > start else straddling.start
        else:
            # 1. 先在靠后舒适区间 [soft//3, soft] 找最优语义切点，避免切得过碎
            preferred_low = start + max(1, soft // 3)
            cut = _find_best_boundary(text, start, preferred_low, soft_end, spans)

            # 2. 若后半段没有自然切点（例如后半段全被不可拆对象占满），放宽到整个前半段
            if cut == -1 and preferred_low > start + 1:
                cut = _find_best_boundary(text, start, start + 1, preferred_low, spans)

            # 3. soft_limit 内完全没有自然切点：向前探寻至 hard_limit 内的首个自然边界
            if cut == -1 and hard_end > soft_end:
                cut = _find_next_boundary(text, start, soft_end, hard_end, spans)

            # 4. 连 hard_limit 内都没有自然边界：按 hard_limit 兜底（避开保护区间内部）
            if cut == -1:
                hard_span = _span_containing(hard_end, spans)
                if hard_span is not None:
                    if hard_span.start > start:
                        cut = hard_span.start
                    elif allow_atomic_overflow:
                        cut = hard_span.end
                    else:
                        cut = _safe_grapheme_cut(text, start, hard_end)
                else:
                    cut = _safe_grapheme_cut(text, start, hard_end)

        # 安全防死循环保障
        if cut <= start:
            cut = _safe_grapheme_cut(text, start, min(n, start + hard))

        piece = text[start:cut].strip()
        if piece:
            chunks.append(piece)
        start = cut

    return chunks


def chunk_code_block(
    code: str,
    *,
    soft_limit: int,
    hard_limit: int,
    fence_lang: str | None = None,
) -> list[str]:
    """按完整行切分超长代码块，严格保留每行前导缩进与空行。

    若提供 ``fence_lang``（如 ``""`` 或 ``"python"``），按 OpenClaw 策略在分段处
    自动闭合与重新开启围栏；为 ``None`` 时输出纯代码文本（适合 QQ 一键复制）。
    """
    cleaned = code.strip("\r\n")
    if not cleaned.strip():
        return []

    soft = max(1, soft_limit)
    hard = max(soft, hard_limit)
    fence_overhead = (len(fence_lang) + 9) if fence_lang is not None else 0
    effective_soft = max(64, soft - fence_overhead)
    effective_hard = max(effective_soft, hard - fence_overhead)

    def _wrap(body: str) -> str:
        if fence_lang is None:
            return body
        return f"```{fence_lang}\n{body}\n```"

    if len(cleaned) <= effective_soft:
        return [_wrap(cleaned)]

    lines = cleaned.splitlines(keepends=True)
    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0

    def _flush() -> None:
        nonlocal current_len
        if not current_lines:
            return
        body = "".join(current_lines).rstrip("\r\n")
        current_lines.clear()
        current_len = 0
        if body.strip():
            chunks.append(_wrap(body))

    for line in lines:
        line_len = len(line)
        # 单行本身超过硬上限时，仅拆该行（保留前导缩进且尽量不劈 URL）
        if line_len > effective_hard:
            _flush()
            indent_len = len(line) - len(line.lstrip(" \t"))
            indent = line[:indent_len]
            rest = line[indent_len:].rstrip("\r\n")
            sub_chunks = chunk_plain_text(
                rest,
                soft_limit=max(64, effective_hard - indent_len),
                hard_limit=max(64, effective_hard - indent_len),
                allow_atomic_overflow=False,
            )
            for idx, sub in enumerate(sub_chunks):
                prefix = indent if idx == 0 else ""
                chunks.append(_wrap(f"{prefix}{sub}"))
            continue

        if current_lines and current_len + line_len > effective_soft:
            _flush()

        current_lines.append(line)
        current_len += line_len

    _flush()
    return chunks
