"""把回答以自然、可复制的分段纯文本发出去，只在真正需要时才折叠成图片。

参考 OpenClaw 分层 chunking 与 YggdrasilBot 思路，结合 BotFooChan 面向 QQ 官方机器人
/ 飞书 / Discord（无 OneBot 合并转发）的实际约束：

1. **三层限制解耦**：
   - 软上限（``segment_max_chars``，默认 350）：阅读节奏目标，允许被完整 URL、
     完整句子、独立代码块或条数预算合并合理突破；
   - 硬上限（``hard_limit``，如 Discord 1900、QQ/飞书 4000）：平台真实发送上限，
     合并与切分均不越界；
   - 条数预算（``max_messages``）：遵守 ``max_segments`` 与 QQ 被动回复上限；
2. **结构与原子保护**：
   - 模型通过空行做自然语义分段，代码块独立成块且按完整行保缩进切分；
   - URL / 行内代码由 :mod:`src.providers.platform.chunking` 硬保护，绝不拦腰劈断；
   - 默认不在末尾自动追加重复的「参考来源」列表，按调用方传入的 ``sources`` 策略决定；
3. **只在真正需要时折叠为图片**（需开启 ``render_image``）：
   - 模型主动调用 ``render_markdown`` 生成的折叠卡片（对比表、公式、长结构化资料）；
   - 正文里夹带了单个 GFM Markdown 表格时，只把该表格单独折成图片，周围正文仍发纯文本；
   - 出现块级 LaTeX 公式、多张表格或清洗后正文总字数超过 ``fold_length`` 时，整条回答
     折叠成 DeepSeek 风格图片避免刷屏（开启 ``send_thinking`` 时附带思维链）；
   - QQ 官方机器人单条纯文本触发外链拦截等发送失败时，仅对失败的那一条降级为卡片图。
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Literal

from nonebot import logger
from nonebot_plugin_alconna.uniseg import Receipt, UniMessage

from src.providers.llm.chat import render_chat, render_markdown_card
from src.providers.llm.citations import ExtractedSource, strip_tracking_utm
from src.providers.llm.text import (
    defang_urls,
    has_display_math,
    is_table_separator,
    strip_markdown,
)
from src.providers.llm.transcript import MAX_SOURCES, Section
from src.providers.platform.chunking import chunk_code_block, chunk_plain_text

from .config import chat_config
from .render_tools import CardRegistry, RenderedCard

_FENCE_LINE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})([^\n]*)$")
_HR_LINE = re.compile(r"^[ \t]*(?:[-*_][ \t]*){3,}$")
_CARD_LINE = re.compile(r"^[ \t]*\[?(card#\d+)\]?[ \t]*$")
_CARD_INLINE = re.compile(r"\[?(card#\d+)\]?")
_LIST_LINE = re.compile(r"^[ \t]*(?:[-*+•]|\d+[.)、])[ \t]+")
_STANDALONE_URL_LINE = re.compile(r"^[ \t]*[(（]?https?://\S+[)）]?[ \t]*$")

# 整条纯文本很短且不含独立代码块/独立链接块时，合在一条里发，避免两句短话连弹两条通知
_SHORT_SINGLE_MESSAGE = 80
# 短引语（如「具体步骤如下：」）不超过这么多字时与紧随其后的正文段落合并
_STUB_LEAD_IN_MAX = 32
_TINY_PARAGRAPH_MAX = 18
# 单个独立代码块在不超平台硬上限的前提下尽量保完整，方便一键复制
_CODE_SINGLE_MIN_LIMIT = 900
# 默认平台单条纯文本硬上限（Discord 由调用方传入 1900）
DEFAULT_HARD_LIMIT = 4000


@dataclass(frozen=True)
class SentItem:
    """实际发出去的一条消息及其回执、入库摘要。"""

    receipt: Receipt
    record_text: str


@dataclass(frozen=True)
class SendResult:
    """一次回答完整发出后的汇总结果。"""

    items: list[SentItem]
    passive_slots_used: int
    folded_to_image: bool = False


@dataclass(frozen=True)
class _Block:
    kind: Literal["text", "code", "table", "card"]
    content: str


SegmentKind = Literal["text", "list", "link", "code", "sources", "image"]


@dataclass(frozen=True)
class _Segment:
    kind: SegmentKind
    text: str = ""
    image: bytes | None = None
    record_text: str = ""


@dataclass(frozen=True)
class _OutboundMessage:
    text: str = ""
    image: bytes | None = None
    record_text: str = ""


def parse_blocks(answer: str, cards: CardRegistry | None = None) -> list[_Block]:
    """把原始回答按围栏代码块、GFM 表格、卡片句柄和普通段落拆成结构化块。"""
    blocks: list[_Block] = []
    prose_lines: list[str] = []
    seen_cards: set[str] = set()

    def _valid_card(handle: str) -> bool:
        return cards is not None and cards.get(handle) is not None

    def _emit_card(handle: str) -> None:
        if handle not in seen_cards:
            seen_cards.add(handle)
            blocks.append(_Block("card", handle))

    def _flush_prose() -> None:
        if not prose_lines:
            return
        raw = "\n".join(prose_lines).strip()
        prose_lines.clear()
        if not raw:
            return
        referenced: list[str] = []

        def _strip_inline_card(m: re.Match[str]) -> str:
            handle = m.group(1)
            if _valid_card(handle):
                referenced.append(handle)
                return ""
            return m.group(0)

        cleaned = _CARD_INLINE.sub(_strip_inline_card, raw)
        cleaned = re.sub(r"[ \t]+([，。！？、；：])", r"\1", cleaned)
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
        if cleaned:
            blocks.append(_Block("text", cleaned))
        for handle in referenced:
            _emit_card(handle)

    lines = answer.splitlines()
    i = 0
    total = len(lines)
    while i < total:
        line = lines[i]

        # 1. 围栏代码块：完整保留内部代码/指令/Wikitext，绝不与 Markdown 表格混淆
        if fence := _FENCE_LINE.match(line):
            _flush_prose()
            marker = fence.group(1)
            fence_char, fence_len = marker[0], len(marker)
            i += 1
            code_lines: list[str] = []
            while i < total:
                stripped = lines[i].lstrip(" \t")
                if (
                    stripped.startswith(fence_char * fence_len)
                    and stripped.strip(fence_char + " \t") == ""
                ):
                    i += 1
                    break
                code_lines.append(lines[i])
                i += 1
            code = "\n".join(code_lines).strip("\n")
            if code.strip():
                blocks.append(_Block("code", code))
            continue

        # 2. 空行或水平分割线：结束当前正文段落
        if not line.strip() or _HR_LINE.match(line):
            _flush_prose()
            i += 1
            continue

        # 3. 独占一行的卡片句柄（如 [card#1]）
        if (m_card := _CARD_LINE.match(line)) and _valid_card(m_card.group(1)):
            _flush_prose()
            _emit_card(m_card.group(1))
            i += 1
            continue

        # 4. 真正的 GFM 表格（表头含 | 且下一行为分隔线 | --- |）
        if "|" in line and i + 1 < total and is_table_separator(lines[i + 1]):
            _flush_prose()
            table_lines = [line, lines[i + 1]]
            i += 2
            while i < total and lines[i].strip() and "|" in lines[i]:
                table_lines.append(lines[i])
                i += 1
            blocks.append(_Block("table", "\n".join(table_lines)))
            continue

        prose_lines.append(line)
        i += 1

    _flush_prose()

    # 若模型调了 render_markdown 却忘了在正文写 [card#N]，仍把生成的卡片附在末尾
    if cards and not seen_cards:
        for card in cards.all():
            _emit_card(card.handle)

    return blocks


def _format_sources(
    sources: Sequence[ExtractedSource],
    *,
    is_qq: bool,
    include_urls: bool = True,
) -> str:
    picked = list(sources)[:MAX_SOURCES]
    if not picked:
        return ""
    if is_qq and not include_urls:
        lines = [f"{i}. {s.name} － {s.site}" for i, s in enumerate(picked, 1)]
    else:
        lines = []
        for i, s in enumerate(picked, 1):
            url = strip_tracking_utm(s.url)
            if url:
                lines.append(f"{i}. {s.name}\n{url}")
            else:
                lines.append(f"{i}. {s.name}")
    return "参考来源：\n" + "\n".join(lines)


def _is_list_block(text: str) -> bool:
    lines = [line for line in text.splitlines() if line.strip()]
    return bool(lines) and all(_LIST_LINE.match(line) for line in lines)


def _is_link_block(text: str) -> bool:
    """判断片段是否是独立链接块（纯 URL 或「短标题 + 单独一行 URL」）。"""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return False
    if len(lines) == 1:
        return _STANDALONE_URL_LINE.match(lines[0]) is not None
    if len(lines) == 2:
        return len(lines[0]) <= 60 and _STANDALONE_URL_LINE.match(lines[1]) is not None
    return all(_STANDALONE_URL_LINE.match(line) is not None for line in lines)


def _is_lead_in(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) <= _TINY_PARAGRAPH_MAX and "\n" not in stripped:
        return True
    if len(stripped) <= _STUB_LEAD_IN_MAX and stripped.endswith(
        (":", "：", "如下", "以下")
    ):
        return True
    return False


def _classify_prose_kind(text: str) -> SegmentKind:
    if _is_link_block(text):
        return "link"
    if _is_list_block(text):
        return "list"
    return "text"


def _coalesce_text_run(
    run: list[_Segment],
    *,
    segment_max_chars: int,
    hard_limit: int,
) -> list[_Segment]:
    """整理一段连续的非图片块：合并碎片引语/列表、安全切分超长块、保留代码块缩进。"""
    if not run:
        return []

    effective_hard = max(segment_max_chars, hard_limit)

    # 1. 合并相邻短引语和连续单条列表，避免拆成过多零碎短消息
    merged: list[_Segment] = []
    for seg in run:
        if (
            merged
            and merged[-1].kind in ("text", "list")
            and seg.kind in ("text", "list")
            and len(merged[-1].text) + len(seg.text) + 2 <= segment_max_chars
            and (
                (merged[-1].kind == "text" and _is_lead_in(merged[-1].text))
                or (merged[-1].kind == "list" and seg.kind == "list")
            )
        ):
            sep = "\n" if (merged[-1].kind == "list" and seg.kind == "list") else "\n\n"
            combined = f"{merged[-1].text}{sep}{seg.text}"
            new_kind: SegmentKind = (
                "list" if merged[-1].kind == "list" and seg.kind == "list" else "text"
            )
            merged[-1] = _Segment(new_kind, text=combined, record_text=combined)
        else:
            merged.append(seg)

    # 2. 对超过软上限的大块做结构保护切分：
    #    - 代码块按完整行切分，严格保留缩进；
    #    - 独立链接块在硬上限内保持整条不断链；
    #    - 正文/列表/来源走 OpenClaw 分层切分，硬保护完整 URL。
    sized: list[_Segment] = []
    code_soft = min(effective_hard, max(segment_max_chars * 2, _CODE_SINGLE_MIN_LIMIT))
    for seg in merged:
        if seg.kind == "code":
            if len(seg.text) <= code_soft:
                sized.append(seg)
                continue
            for chunk in chunk_code_block(
                seg.text, soft_limit=code_soft, hard_limit=effective_hard
            ):
                sized.append(_Segment("code", text=chunk, record_text=chunk))
            continue

        if seg.kind == "link" and len(seg.text) <= effective_hard:
            sized.append(seg)
            continue

        if len(seg.text) <= segment_max_chars:
            sized.append(seg)
            continue

        for chunk in chunk_plain_text(
            seg.text,
            soft_limit=segment_max_chars,
            hard_limit=effective_hard,
            allow_atomic_overflow=True,
        ):
            chunk_kind: SegmentKind = (
                "link"
                if seg.kind in ("text", "list") and _is_link_block(chunk)
                else seg.kind
            )
            sized.append(_Segment(chunk_kind, text=chunk, record_text=chunk))

    return sized


def _merge_penalty(left_kind: SegmentKind, right_kind: SegmentKind) -> int:
    """类型感知合并代价：优先合并普通段落，尽量保代码块与独立链接块干净独立。"""
    if "code" in (left_kind, right_kind):
        return 600
    if "link" in (left_kind, right_kind) or "sources" in (left_kind, right_kind):
        return 350
    if left_kind == "list" and right_kind == "list":
        return -40
    return 0


def _pack_to_budget(
    segments: list[_Segment],
    *,
    max_messages: int,
    hard_limit: int = DEFAULT_HARD_LIMIT,
) -> list[_OutboundMessage]:
    """把待发片段压进 ``max_messages`` 条以内，不超 ``hard_limit`` 并保代码/链接。"""
    limit = max(1, max_messages)
    effective_hard = max(200, hard_limit)

    items = [
        _OutboundMessage(
            text=s.text, image=s.image, record_text=s.record_text or s.text
        )
        for s in segments
        if s.text or s.image is not None
    ]
    kinds: list[SegmentKind] = [
        s.kind for s in segments if s.text or s.image is not None
    ]

    # 整条纯文本很短且无图、无独立代码块/独立链接块时直接合为 1 条
    if (
        len(items) > 1
        and all(k in ("text", "list") for k in kinds)
        and (
            sum(len(item.text) for item in items) + 2 * (len(items) - 1)
            <= min(_SHORT_SINGLE_MESSAGE, effective_hard)
        )
    ):
        joined = "\n\n".join(item.text for item in items)
        return [_OutboundMessage(text=joined, record_text=joined)]

    # 阶段 1：在不超过平台 hard_limit 的前提下，优先合并相邻普通段落
    while len(items) > limit:
        best_idx = -1
        best_score = float("inf")
        for idx in range(len(items) - 1):
            if items[idx].image is not None or items[idx + 1].image is not None:
                continue
            combined_len = len(items[idx].text) + len(items[idx + 1].text) + 2
            if combined_len > effective_hard:
                continue
            score = combined_len + _merge_penalty(kinds[idx], kinds[idx + 1])
            if score < best_score:
                best_score = score
                best_idx = idx
        if best_idx == -1:
            break
        left, right = items[best_idx], items[best_idx + 1]
        sep = (
            "\n"
            if kinds[best_idx] == "list" and kinds[best_idx + 1] == "list"
            else "\n\n"
        )
        joined = f"{left.text}{sep}{right.text}".strip()
        items[best_idx : best_idx + 2] = [
            _OutboundMessage(text=joined, record_text=joined)
        ]
        pair = (kinds[best_idx], kinds[best_idx + 1])
        if "code" in pair:
            new_kind: SegmentKind = "code"
        elif "link" in pair:
            new_kind = "link"
        elif "sources" in pair:
            new_kind = "sources"
        elif pair == ("list", "list"):
            new_kind = "list"
        else:
            new_kind = "text"
        kinds[best_idx : best_idx + 2] = [new_kind]

    # 阶段 2：若仍超出条数上限，把纯文本与相邻纯图片拼成同一条图文消息
    while len(items) > limit:
        merged_pair = False
        for idx in range(len(items) - 1):
            a, b = items[idx], items[idx + 1]
            if a.image is None and b.image is not None and not b.text:
                rec = "\n".join(p for p in (a.record_text, b.record_text) if p)
                items[idx : idx + 2] = [
                    _OutboundMessage(text=a.text, image=b.image, record_text=rec)
                ]
                kinds[idx : idx + 2] = ["image"]
                merged_pair = True
                break
            if a.image is not None and not a.text and b.image is None:
                rec = "\n".join(p for p in (a.record_text, b.record_text) if p)
                items[idx : idx + 2] = [
                    _OutboundMessage(text=b.text, image=a.image, record_text=rec)
                ]
                kinds[idx : idx + 2] = ["image"]
                merged_pair = True
                break
        if not merged_pair:
            break

    # 阶段 3：极端兜底（例如剩余 1 条预算但文字超过硬上限，或有多张图）
    if len(items) > limit:
        logger.warning(
            f"回答共 {len(items)} 段超出可用消息条数上限 {limit}"
            f"（hard_limit={effective_hard}），已截断尾部"
        )
        items = items[:limit]
    return items


def should_fold_full(
    answer: str,
    sections: Sequence[Section],
    blocks: Sequence[_Block],
    *,
    fold_length: int | None = None,
) -> bool:
    """判断是否真正需要把整条回答折叠成一张长图。

    ``send_thinking`` 仅决定折叠成图时是否附带思维链，不主动触发整篇转图，
    免得推理模型每句话都被打成图片。
    """
    _ = sections
    if not chat_config.render_image:
        return False

    has_cards = any(b.kind == "card" for b in blocks)
    if has_cards:
        # 模型已主动用 render_markdown 折出卡片时，正文保持纯文本方便复制，不丢弃卡片
        return False

    table_count = sum(1 for b in blocks if b.kind == "table")
    if table_count > 1:
        return True

    if has_display_math(answer):
        return True

    plain_len = sum(
        len(strip_markdown(b.content) if b.kind == "text" else b.content)
        for b in blocks
        if b.kind in ("text", "code")
    )
    limit = fold_length if fold_length is not None else chat_config.fold_length
    return plain_len > limit


def _build_unimessage(item: _OutboundMessage) -> UniMessage:
    msg = UniMessage()
    if item.text:
        msg = msg.text(item.text)
    if item.image is not None:
        msg = msg.image(raw=item.image)
    return msg


async def _send_one(
    item: _OutboundMessage,
    *,
    reply_to: str | Literal[False],
    is_qq: bool,
) -> tuple[Receipt, str, int]:
    """发送单条消息，返回 ``(回执, 入库摘要, 消耗的发送次数)``。

    QQ 官方机器人可能因正文含未报备外链拒绝纯文本发送，此时仅对当前这一条降级：
    开启 ``render_image`` 时折成卡片图，否则对 URL 做可读化改写后重试一次。
    """
    attempts = 0
    try:
        attempts += 1
        receipt = await _build_unimessage(item).send(reply_to=reply_to)
        return receipt, item.record_text or item.text, attempts
    except Exception as first_err:
        if not is_qq or item.image is not None or not item.text:
            raise
        logger.opt(exception=first_err).warning(
            "QQ 纯文本分段发送失败（可能触发外链或内容限制），尝试降级重发该段"
        )
        if chat_config.render_image:
            try:
                card = await render_markdown_card(item.text)
                attempts += 1
                receipt = await UniMessage.image(raw=card.data).send(reply_to=reply_to)
                return receipt, item.record_text or item.text, attempts
            except Exception as card_err:
                logger.opt(exception=card_err).warning(
                    "失败分段转图也失败，尝试改写链接"
                )

        defanged = defang_urls(item.text)
        if defanged != item.text:
            attempts += 1
            receipt = await UniMessage.text(defanged).send(reply_to=reply_to)
            return receipt, defanged, attempts
        raise


async def send_answer(
    message_id: str,
    answer: str,
    sections: list[Section],
    *,
    cards: CardRegistry | None = None,
    sources: Sequence[ExtractedSource] = (),
    include_source_urls: bool = True,
    is_qq: bool = False,
    max_messages: int | None = None,
    hard_limit: int = DEFAULT_HARD_LIMIT,
) -> SendResult:
    """发出回答：默认按段发可复制纯文本，仅在真正需要时折叠为图片。"""
    blocks = parse_blocks(answer, cards)

    # 1. 真正需要整篇折叠（块级公式 / 多表格 / 超出 fold_length）
    if should_fold_full(answer, sections, blocks):
        try:
            image = await render_chat(sections, fallback=answer)
        except Exception as e:
            logger.opt(exception=e).warning("长回答折叠渲染图片失败，改发分段纯文本")
        else:
            receipt = await UniMessage.image(raw=image.data).send(reply_to=message_id)
            summary = strip_markdown(answer) or answer
            return SendResult(
                items=[SentItem(receipt=receipt, record_text=summary)],
                passive_slots_used=1,
                folded_to_image=True,
            )

    # 2. 构建分段消息序列：正文/代码块/链接块走可复制纯文本，卡片与单个表格走独立图片
    segment_max = chat_config.segment_max_chars
    msg_limit = max(1, max_messages or chat_config.max_segments)
    effective_hard = max(segment_max, hard_limit)

    segments: list[_Segment] = []
    text_run: list[_Segment] = []

    def _flush_run() -> None:
        if not text_run:
            return
        segments.extend(
            _coalesce_text_run(
                text_run,
                segment_max_chars=segment_max,
                hard_limit=effective_hard,
            )
        )
        text_run.clear()

    for block in blocks:
        if block.kind == "text":
            cleaned = strip_markdown(block.content)
            if cleaned:
                text_run.append(
                    _Segment(
                        _classify_prose_kind(cleaned),
                        text=cleaned,
                        record_text=cleaned,
                    )
                )
        elif block.kind == "code":
            if block.content.strip():
                text_run.append(
                    _Segment("code", text=block.content, record_text=block.content)
                )
        elif block.kind == "card":
            card: RenderedCard | None = cards.get(block.content) if cards else None
            if card is not None:
                _flush_run()
                segments.append(
                    _Segment("image", image=card.data, record_text=card.record_text())
                )
        elif block.kind == "table":
            if chat_config.render_image:
                try:
                    rendered = await render_markdown_card(block.content)
                except Exception as e:
                    logger.opt(exception=e).warning("表格折叠渲染失败，改发纯文本")
                else:
                    _flush_run()
                    preview = " ".join(block.content.splitlines()[:3])[:160]
                    segments.append(
                        _Segment(
                            "image",
                            image=rendered.data,
                            record_text=f"[表格图片] {preview}",
                        )
                    )
                    continue
            text_run.append(
                _Segment("text", text=block.content, record_text=block.content)
            )

    _flush_run()

    # 3. 仅在调用方明确要求附带来源时追加（如 source_display=append 或显式兜底）
    if sources:
        sources_text = _format_sources(
            sources, is_qq=is_qq, include_urls=include_source_urls
        )
        if sources_text:
            for chunk in chunk_plain_text(
                sources_text,
                soft_limit=max(segment_max, 500),
                hard_limit=effective_hard,
                allow_atomic_overflow=True,
            ):
                segments.append(_Segment("sources", text=chunk, record_text=chunk))

    outbound = _pack_to_budget(
        segments, max_messages=msg_limit, hard_limit=effective_hard
    )
    if not outbound:
        fallback_text = strip_markdown(answer) or answer.strip()
        outbound = [_OutboundMessage(text=fallback_text, record_text=fallback_text)]

    # 4. 顺序发出：首条引用提问，后续直接连发并间隔短暂延迟保证到达顺序
    sent_items: list[SentItem] = []
    passive_used = 0
    delay_s = chat_config.segment_delay_ms / 1000.0
    for idx, item in enumerate(outbound):
        if idx > 0 and delay_s > 0:
            await asyncio.sleep(delay_s)
        reply_arg: str | Literal[False] = message_id if idx == 0 else False
        try:
            receipt, rec_text, attempts = await _send_one(
                item, reply_to=reply_arg, is_qq=is_qq
            )
        except Exception as e:
            if idx == 0:
                raise
            logger.opt(exception=e).warning(
                f"第 {idx + 1}/{len(outbound)} 段消息发送失败，"
                f"保留已发出的 {len(sent_items)} 段"
            )
            break
        passive_used += attempts
        sent_items.append(SentItem(receipt=receipt, record_text=rec_text))

    return SendResult(
        items=sent_items,
        passive_slots_used=passive_used,
        folded_to_image=False,
    )
