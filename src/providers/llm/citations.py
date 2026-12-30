"""模型引用提取、展示层行内引用剥离与来源汇总。

核心原则：
1. **原始模型历史只读**：绝不改写 ``ModelMessage`` / ``TextPart`` 本身，确保
   ``threads`` 中的多轮上下文与 OpenAI Responses ``url_citation`` 回放不受影响；
2. **区分 Anchor 语义**：仅剥离 ``MarkerCitationAnchor``（如 OpenAI 写入正文的
   引用链接标记），绝不按 ``ContentCitationAnchor``（如 Anthropic 覆盖整段正文
   结论的锚点）删文字；
3. **保留句法通顺**：自动附在句末的括号引用（如 ``([domain](url))``）整组移除；
   嵌入句子语法中的非括号 Markdown 链接（如 ``据[香港01](url)报道``）保留可读
   标签、仅去链接。
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
import json
import re
from typing import Literal
from urllib.parse import urlparse

from pydantic_ai.messages import (
    BaseToolCallPart,
    BaseToolReturnPart,
    Citation,
    MarkerCitationAnchor,
    ModelMessage,
    ModelResponse,
    TextPart,
    WebCitationSource,
)

from src.providers.llm import split_inline_thinking
from src.providers.llm.transcript import AnswerSection, Section, ToolSection

SourceOrigin = Literal["cited", "explicit", "consulted"]

# OpenAI 追踪参数（仅保守清除精确匹配的 utm_source，不重建整个 query string）
_TRACKING_UTM_RE = re.compile(
    r"([?&])utm_source=(?:openai|chatgpt\.com)(?:&|(?=#|$))",
    re.IGNORECASE,
)
# 无 annotations 元数据时的保守兜底正则（中转站/代理常见）
_RAW_FILE_CITATION_RE = re.compile(r"【[^】\n]{1,64}†[^】\n]{1,32}】")
_RAW_UNICODE_CITE_RE = re.compile(r"\ue200cite[^\ue201\n]*\ue201")
_MD_LINK_BALANCED_RE = re.compile(
    r"\[([^\]]+)\]\((https?://(?:[^()\s]+|\([^()\s]*\))+)\)"
)
_BARE_URL_RE = re.compile(r"https?://[^\s<>\"'）)】》」』]+")
_DOMAIN_LABEL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+(?:/[^\s]*)?$",
    re.IGNORECASE,
)
_NUMERIC_LABEL_RE = re.compile(r"^[\d,\s\-–—·]+$")
_FENCE_LINE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})([^\n]*)$")
_OPEN_PARENS = {"(": ")", "（": "）"}


@dataclass(frozen=True)
class ExtractedSource:
    """从单轮模型回答中提取出的结构化网页来源。"""

    url: str
    title: str = ""
    origin: SourceOrigin = "cited"

    @property
    def site(self) -> str:
        return urlparse(self.url).netloc.removeprefix("www.")

    @property
    def name(self) -> str:
        return self.title or self.site or self.url


@dataclass(frozen=True)
class CitationExtraction:
    """展示层文本与结构化来源的提取结果。"""

    display_text: str
    sources: list[ExtractedSource]
    stripped_count: int = 0


def strip_tracking_utm(url: str) -> str:
    """保守移除 OpenAI 自动附加的 ``utm_source=openai`` / ``chatgpt.com`` 参数。

    不做 ``urlencode`` 全量重建，避免破坏带签名、参数顺序敏感或特殊编码的链接。
    """
    if "utm_source=" not in url.lower():
        return url

    def _replace(match: re.Match[str]) -> str:
        prefix = match.group(1)
        full = match.group(0)
        # 若原本是 ?utm_source=openai&foo=1，保留 ? 给后面的参数
        if prefix == "?" and full.endswith("&"):
            return "?"
        # 若原本是 &utm_source=openai&foo=1，保留一个 &
        if prefix == "&" and full.endswith("&"):
            return "&"
        return ""

    cleaned = _TRACKING_UTM_RE.sub(_replace, url)
    # 清理移除尾参后可能残留的孤立 ? 或 &
    return re.sub(r"[?&](?=#|$)", "", cleaned)


def _trim_url_tail(url: str) -> str:
    """裁掉裸 URL 末尾可能误带入的未配对右括号或标点。"""
    while url:
        last = url[-1]
        if last in ".,!?;:。，！？；：、":
            url = url[:-1]
            continue
        if last == ")" and url.count(")") > url.count("("):
            url = url[:-1]
            continue
        if last == "]" and url.count("]") > url.count("["):
            url = url[:-1]
            continue
        break
    return url


def _is_domain_or_marker_label(label: str, url: str) -> bool:
    """判断 Markdown 链接标签是否只是域名、链接本身或编号（而非句子正文词）。"""
    clean_label = label.strip().strip("[]()")
    if not clean_label:
        return True
    if _NUMERIC_LABEL_RE.fullmatch(clean_label):
        return True
    if clean_label == url or clean_label == strip_tracking_utm(url):
        return True
    site = urlparse(url).netloc.removeprefix("www.").lower()
    lowered = clean_label.lower().removeprefix("www.")
    if site and (lowered == site or lowered.startswith(f"{site}/")):
        return True
    return _DOMAIN_LABEL_RE.fullmatch(clean_label) is not None


def _is_openai_tracking_url(url: str) -> bool:
    lowered = url.lower()
    return "utm_source=openai" in lowered or "utm_source=chatgpt.com" in lowered


def _final_response_text_parts(
    messages: Sequence[ModelMessage],
) -> list[TextPart]:
    """提取与 ``result.output`` 对应的最终 ``ModelResponse`` 文本片段。

    pydantic-ai 在单次响应中若包含原生工具调用，``result.output`` 只取最后一个
    工具调用之后的 ``TextPart``，避免把「我查一下」之类前置过渡语拼进正文。
    """
    last_response = next(
        (msg for msg in reversed(messages) if isinstance(msg, ModelResponse)),
        None,
    )
    if last_response is None:
        return []

    last_tool_idx = -1
    for idx, part in enumerate(last_response.parts):
        if isinstance(part, BaseToolCallPart | BaseToolReturnPart):
            last_tool_idx = idx

    after_tool = [
        part
        for part in last_response.parts[last_tool_idx + 1 :]
        if isinstance(part, TextPart) and part.content
    ]
    if after_tool:
        return after_tool
    return [
        part
        for part in last_response.parts
        if isinstance(part, TextPart) and part.content
    ]


def _parts_align_with_output(parts: Sequence[TextPart], output_text: str) -> bool:
    """校验定位到的 ``TextPart`` 拼接结果是否与 ``result.output`` 一致。"""
    if not parts:
        return False
    joined = "".join(part.content for part in parts)
    if joined == output_text or joined.strip() == output_text.strip():
        return True
    joined_clean, _ = split_inline_thinking(joined)
    output_clean, _ = split_inline_thinking(output_text)
    return joined_clean == output_clean


_REMOVED_SENTINEL = "\x01"
_EMPTY_WRAPPED_SENTINEL_RE = re.compile(
    r"[ \t]*[(（][\s,，、;；·]*"
    + _REMOVED_SENTINEL
    + r"(?:[\s,，、;；·]*"
    + _REMOVED_SENTINEL
    + r")*[\s,，、;；·]*[)）]"
)
_SENTINEL_CLEAN_SPACE_BEFORE_PUNCT_RE = re.compile(
    r"[ \t]*" + _REMOVED_SENTINEL + r"+[ \t]*([，。！？；：、.,!?;:])"
)
_SENTINEL_BETWEEN_SPACES_RE = re.compile(r"([ \t]+)" + _REMOVED_SENTINEL + r"+([ \t]+)")
_SENTINEL_TRAILING_LINE_RE = re.compile(
    r"[ \t]*" + _REMOVED_SENTINEL + r"+[ \t]*(?=\n|$)"
)


def _strip_part_marker_citations(
    text: str,
    citations: Sequence[Citation] | None,
    *,
    strip_inline: bool,
) -> tuple[str, list[ExtractedSource], int]:
    """基于单个 ``TextPart`` 的原始坐标提取来源并按需剥离 ``MarkerCitationAnchor``。"""
    sources: list[ExtractedSource] = []
    if not citations:
        return text, sources, 0

    marker_ranges: list[tuple[int, int]] = []
    for citation in citations:
        for src in citation.sources:
            if isinstance(src, WebCitationSource) and src.url.startswith("http"):
                sources.append(
                    ExtractedSource(
                        url=src.url,
                        title=(src.title or "").strip(),
                        origin="cited",
                    )
                )
        if not strip_inline:
            continue
        anchor = citation.anchor
        if isinstance(anchor, MarkerCitationAnchor):
            if 0 <= anchor.start < anchor.end <= len(text):
                marker_ranges.append((anchor.start, anchor.end))

    if not strip_inline or not marker_ranges:
        return text, sources, 0

    # 排序并去重/合并重叠区间
    marker_ranges.sort()
    merged: list[tuple[int, int]] = []
    for start, end in marker_ranges:
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    stripped_count = 0
    result = text
    # 倒序切片保证靠前坐标始终准确
    for start, end in reversed(merged):
        span_text = result[start:end]
        replacement = _replacement_for_marker_span(result, start, end, span_text)
        if replacement is None:
            continue
        result = result[:start] + replacement + result[end:]
        stripped_count += 1

    if stripped_count > 0:
        result = _finalize_sentinels(result)

    return result, sources, stripped_count


def _is_wrapped_by_parens(text: str, start: int, end: int) -> bool:
    """判断 ``text[start:end]`` 是否被紧邻的括号 ``(...)`` 或 ``（...）`` 包裹。"""
    left = start - 1
    while left >= 0 and text[left] in " \t,，、;；":
        left -= 1
    right = end
    while right < len(text) and text[right] in " \t,，、;；":
        right += 1
    if left < 0 or right >= len(text):
        return False
    return _OPEN_PARENS.get(text[left]) == text[right]


def _replacement_for_marker_span(
    full_text: str, start: int, end: int, span_text: str
) -> str | None:
    """决定一个 ``MarkerCitationAnchor`` 区间在剥离时替换成什么。

    - 整组括号引用、域名/编号 Markdown 链接、裸 URL 引用 -> 移除（占位 sentinel）
    - 嵌入句子语法里的非括号中文/自然语 Markdown 链接 -> 保留可读标签文本
    """
    stripped = span_text.strip()
    if not stripped:
        return None

    # 1. 本身就是括号包着的完整引用，如 ([domain.com](https://...))
    if (
        len(stripped) >= 2
        and _OPEN_PARENS.get(stripped[0]) == stripped[-1]
        and (
            _MD_LINK_BALANCED_RE.search(stripped) is not None
            or _BARE_URL_RE.search(stripped) is not None
        )
    ):
        return _REMOVED_SENTINEL

    # 2. Markdown 链接 [label](url)
    if md_match := _MD_LINK_BALANCED_RE.fullmatch(stripped):
        label, url = md_match.group(1).strip(), md_match.group(2).strip()
        if _is_wrapped_by_parens(full_text, start, end) or _is_domain_or_marker_label(
            label, url
        ):
            return _REMOVED_SENTINEL
        # 句子内部语法化链接，如「据 [香港01](url) 报道」-> 保留「香港01」
        return label

    # 3. 裸 URL 或纯编号/标记引用（如 [1]、【4:1†source】）
    if (
        _BARE_URL_RE.fullmatch(stripped) is not None
        or _RAW_FILE_CITATION_RE.fullmatch(stripped) is not None
        or _RAW_UNICODE_CITE_RE.fullmatch(stripped) is not None
        or re.fullmatch(r"\[\d+\]", stripped) is not None
    ):
        return _REMOVED_SENTINEL

    return None


def _finalize_sentinels(text: str) -> str:
    """把剥离引用留下的占位符连同空壳括号和多余空格清理干净，不破坏换行和缩进。"""
    cleaned = _EMPTY_WRAPPED_SENTINEL_RE.sub(_REMOVED_SENTINEL, text)
    cleaned = _SENTINEL_CLEAN_SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)
    cleaned = _SENTINEL_TRAILING_LINE_RE.sub("", cleaned)
    cleaned = _SENTINEL_BETWEEN_SPACES_RE.sub(" ", cleaned)
    cleaned = cleaned.replace(_REMOVED_SENTINEL, "")
    return cleaned


def _strip_fallback_citations_outside_code(text: str) -> tuple[str, int]:
    """针对未返回 ``annotations`` 的中转/兼容服务，保守清理残留自动引用标记。

    绝不修改围栏代码块内部；只清理明确的 OpenAI 引用特征（文件/Unicode 标记，
    以及括号包裹的域名或带 ``utm_source=openai`` / ``chatgpt.com`` 的 Markdown 引用）。
    """
    if not text:
        return text, 0

    out_lines: list[str] = []
    fence_char = ""
    fence_len = 0
    removed = 0

    for line in text.splitlines(keepends=True):
        if not fence_char:
            if m := _FENCE_LINE_RE.match(line):
                marker = m.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                out_lines.append(line)
                continue

            new_line = line
            new_line, n1 = _RAW_FILE_CITATION_RE.subn(_REMOVED_SENTINEL, new_line)
            new_line, n2 = _RAW_UNICODE_CITE_RE.subn(_REMOVED_SENTINEL, new_line)
            removed += n1 + n2

            def _sub_paren_cite(m: re.Match[str]) -> str:
                nonlocal removed
                # 检查整组括号里的所有 Markdown 链接是否都是域名标签或带 openai 追踪参数
                inner = m.group(0)
                links = _MD_LINK_BALANCED_RE.findall(inner)
                if not links:
                    return inner
                if all(
                    _is_domain_or_marker_label(lbl, url) or _is_openai_tracking_url(url)
                    for lbl, url in links
                ):
                    removed += len(links)
                    return _REMOVED_SENTINEL
                return inner

            # 处理单组或多组逗号分隔的括号自动引用，如 ([a.com](url), [b.com](url))
            new_line = re.sub(
                r"[ \t]*[(（]\s*"
                r"(?:\[[^\]]{1,80}\]\(https?://(?:[^()\s]+|\([^()\s]*\))+\)"
                r"(?:\s*[,，、;；]\s*\[[^\]]{1,80}\]\(https?://(?:[^()\s]+|\([^()\s]*\))+\))*)"
                r"\s*[)）]",
                _sub_paren_cite,
                new_line,
            )

            # 清理无外层括号但明确带 utm_source=openai/chatgpt.com 的行内链接
            def _sub_utm_md_link(m: re.Match[str]) -> str:
                nonlocal removed
                label, url = m.group(1).strip(), m.group(2).strip()
                if not _is_openai_tracking_url(url):
                    return m.group(0)
                removed += 1
                if _is_domain_or_marker_label(label, url):
                    return _REMOVED_SENTINEL
                return label

            new_line = _MD_LINK_BALANCED_RE.sub(_sub_utm_md_link, new_line)

            if _REMOVED_SENTINEL in new_line:
                new_line = _finalize_sentinels(new_line)
            out_lines.append(new_line)
        else:
            out_lines.append(line)
            stripped = line.lstrip(" \t").rstrip("\r\n")
            if (
                stripped.startswith(fence_char * fence_len)
                and stripped.strip(fence_char + " \t") == ""
            ):
                fence_char = ""
                fence_len = 0

    return "".join(out_lines), removed


def _extract_urls_from_value(value: object, depth: int = 0) -> list[ExtractedSource]:
    """从工具返回（含 JSON 字符串，如 ``mw_quick_search``）中递归收集网页来源。"""
    if depth > 4:
        return []
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return []
            return _extract_urls_from_value(parsed, depth + 1)
        return []

    found: list[ExtractedSource] = []
    if isinstance(value, dict):
        url = value.get("url")
        if isinstance(url, str) and url.startswith("http"):
            title = value.get("title")
            found.append(
                ExtractedSource(
                    url=url,
                    title=title.strip() if isinstance(title, str) else "",
                    origin="consulted",
                )
            )
        else:
            for item in value.values():
                found.extend(_extract_urls_from_value(item, depth + 1))
    elif isinstance(value, list):
        for item in value:
            found.extend(_extract_urls_from_value(item, depth + 1))
    return found


def _extract_explicit_links_from_text(text: str) -> list[ExtractedSource]:
    """从原始回答正文中提取 Markdown 链接与裸 URL（不含代码块内）。"""
    found: list[ExtractedSource] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        if not fence_char:
            if m := _FENCE_LINE_RE.match(line):
                marker = m.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            md_urls: set[str] = set()
            for label, url in _MD_LINK_BALANCED_RE.findall(line):
                clean_url = _trim_url_tail(url.strip())
                md_urls.add(clean_url)
                title = (
                    ""
                    if _is_domain_or_marker_label(label, clean_url)
                    else label.strip()
                )
                found.append(
                    ExtractedSource(url=clean_url, title=title, origin="explicit")
                )
            for raw_url in _BARE_URL_RE.findall(line):
                clean_url = _trim_url_tail(raw_url)
                if clean_url and clean_url not in md_urls:
                    found.append(
                        ExtractedSource(url=clean_url, title="", origin="explicit")
                    )
        else:
            stripped = line.lstrip(" \t")
            if (
                stripped.startswith(fence_char * fence_len)
                and stripped.strip(fence_char + " \t") == ""
            ):
                fence_char = ""
                fence_len = 0
    return found


def _dedupe_sources(sources: Sequence[ExtractedSource]) -> list[ExtractedSource]:
    """按规范化 URL 去重，优先保留 cited > explicit > consulted 与更完整的标题。"""
    priority = {"cited": 0, "explicit": 1, "consulted": 2}
    by_key: dict[str, ExtractedSource] = {}
    order: list[str] = []

    for src in sources:
        if not src.url.startswith("http"):
            continue
        key = strip_tracking_utm(src.url)
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = src
            order.append(key)
            continue
        # 若新来源优先级更高或补全了标题，更新条目但保持首次出现顺序
        better_origin = (
            src.origin
            if priority[src.origin] < priority[existing.origin]
            else existing.origin
        )
        better_title = existing.title or src.title
        # 优先保留不含 utm_source 的干净原链接，否则保留原值
        better_url = (
            src.url
            if _is_openai_tracking_url(existing.url)
            and not _is_openai_tracking_url(src.url)
            else existing.url
        )
        by_key[key] = ExtractedSource(
            url=better_url, title=better_title, origin=better_origin
        )

    return [by_key[key] for key in order]


def extract_response_citations(
    messages: Sequence[ModelMessage],
    output_text: str,
    *,
    strip_inline: bool,
) -> CitationExtraction:
    """从一轮运行结果中统一提取来源并生成展示文本。

    处理顺序严格遵守：
    1. 在原始 ``TextPart.content`` 坐标下读取 ``TextPart.citations`` 并剥离
       ``MarkerCitationAnchor``；
    2. 剥离内联 ``<think>``；
    3. 当 ``strip_inline=True`` 时对无 ``annotations`` 的中转/残余引用做保守兜底；
    4. 汇总 ``cited``（结构化引用）、``explicit``（正文链接）与 ``consulted``
       （工具返回链接）供 ``SourceStore`` 与按需展示使用。
    """
    all_sources: list[ExtractedSource] = []

    # 1. 收集所有消息中结构化引用与工具查阅来源
    for msg in messages:
        if isinstance(msg, ModelResponse):
            for part in msg.parts:
                if isinstance(part, TextPart) and part.citations:
                    for citation in part.citations:
                        for src in citation.sources:
                            if isinstance(
                                src, WebCitationSource
                            ) and src.url.startswith("http"):
                                all_sources.append(
                                    ExtractedSource(
                                        url=src.url,
                                        title=(src.title or "").strip(),
                                        origin="cited",
                                    )
                                )
        for part in msg.parts:
            if isinstance(part, BaseToolReturnPart):
                all_sources.extend(
                    _extract_urls_from_value(
                        part.content_items(mode="jsonable", wrap_if_error=False)
                    )
                )

    # 2. 对最终输出对应的 TextPart 执行精确坐标剥离
    final_parts = _final_response_text_parts(messages)
    stripped_count = 0
    if _parts_align_with_output(final_parts, output_text):
        cleaned_chunks: list[str] = []
        raw_joined = ""
        for part in final_parts:
            raw_joined += part.content
            cleaned_part, part_sources, count = _strip_part_marker_citations(
                part.content, part.citations, strip_inline=strip_inline
            )
            all_sources.extend(part_sources)
            stripped_count += count
            cleaned_chunks.append(cleaned_part)
        all_sources.extend(_extract_explicit_links_from_text(raw_joined))
        display_text, _ = split_inline_thinking("".join(cleaned_chunks))
    else:
        all_sources.extend(_extract_explicit_links_from_text(output_text))
        display_text, _ = split_inline_thinking(output_text)

    # 3. 兜底清理没有返回 annotations 的中转站/模型残留引用
    if strip_inline and display_text:
        display_text, fallback_count = _strip_fallback_citations_outside_code(
            display_text
        )
        stripped_count += fallback_count

    display_text = re.sub(r"\n{3,}", "\n\n", display_text).strip()
    return CitationExtraction(
        display_text=display_text,
        sources=_dedupe_sources(all_sources),
        stripped_count=stripped_count,
    )


def clean_sections_for_display(
    sections: Sequence[Section],
    display_answer: str,
    *,
    hide_web_sources: bool,
) -> list[Section]:
    """让整篇转图路径（``render_chat``）与纯文本路径遵守同一套引用展示策略。"""
    cleaned: list[Section] = []
    answer_indices = [
        idx for idx, sec in enumerate(sections) if isinstance(sec, AnswerSection)
    ]
    last_answer_idx = answer_indices[-1] if answer_indices else -1

    for idx, sec in enumerate(sections):
        if isinstance(sec, AnswerSection):
            if idx == last_answer_idx:
                cleaned.append(AnswerSection(display_answer))
            elif hide_web_sources:
                text, _ = _strip_fallback_citations_outside_code(sec.text)
                if text.strip():
                    cleaned.append(AnswerSection(text.strip()))
            else:
                cleaned.append(sec)
        elif isinstance(sec, ToolSection) and hide_web_sources and sec.sources:
            # 隐藏来源列表时不再在长图里展开所有搜索到的网页链接
            cleaned.append(replace(sec, sources=[]))
        else:
            cleaned.append(sec)
    return cleaned
