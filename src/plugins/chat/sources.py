"""聊天回答的网页来源缓存、用户要链接意图识别与按需取回工具。

当回答默认隐藏自动行内引用时：
- 每轮成功发出的回答（及其全部出站分段回执、``recorder`` 编号）都会在
  :class:`SourceStore` 中登记一份结构化来源；
- 用户在同一线程回复「把链接发我」，或换人/不点引用直接 @ 问「刚才那个新闻
  出处发一下」，模型可调用 ``get_answer_sources`` 拿到精确原 URL，避免凭记忆
  重抄超长编码链接或被聊天记录截断；
- 用户在当轮直接要求发链接（如「查一下 XX 并把原文链接发给我」）时，
  :func:`detect_link_intent` 识别为 ``explicit_links``，避免展示层误删链接。
"""

from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
import re
import time
from typing import Any, Literal

from pydantic_ai import Agent

from src.providers.llm.citations import ExtractedSource, strip_tracking_utm

LinkIntent = Literal["default", "explicit_links"]
ScopeKey = tuple[str, str, str]

TOOL_NAMES = frozenset({"get_answer_sources"})
"""排版回答时隐藏该内部取回工具"""

MAX_ANSWERS = 200
"""内存中最多保留的逻辑回答条数（按逻辑回答计数，不因多分段被冲刷）"""
TTL = 6 * 60 * 60
"""来源缓存有效期（秒），与 threads 保持一致"""

# 用户明确拒绝发链接
_NO_LINK_RE = re.compile(
    r"(?:不要|别|不用|无需|不需要|别再|少)(?:发|附|带|贴|给|加)?(?:任何|那些)?(?:链接|网址|url|参考来源|来源)",
    re.IGNORECASE,
)

# 明确索要链接/网址/出处/原文地址的动词+名词组合
_ASK_LINK_BEFORE_RE = re.compile(
    r"(?:发|给|贴|附|附上|带上|列出|提供|要|看看|求|来个|甩个|丢个|补个|补发|找一下|告诉我|把)"
    r"[^\n。！？?!]{0,14}"
    r"(?:链接|网址|url|原链接|原文链接|原文地址|官网地址|下载地址|出处|来源|参考来源|参考链接|论文链接)",
    re.IGNORECASE,
)
_ASK_LINK_AFTER_RE = re.compile(
    r"(?:链接|网址|url|原链接|原文链接|原文地址|官网|官网地址|下载地址|出处|来源|参考来源|参考链接|论文链接)"
    r"[^\n。！？?!]{0,8}"
    r"(?:发|给|贴|呢|在哪|在哪里|是什么|有吗|发我|发一下|发出来|给我|放一下|看一下|丢一下|贴一下)",
    re.IGNORECASE,
)
# 极短的直接追问（如「链接？」「出处」「原文呢」「source?」）
_SHORT_LINK_QUERY_RE = re.compile(
    r"^(?:请问|那|这个|那个|刚才那个|上面那个|顺便)?\s*"
    r"(?:链接|网址|url|原链接|原文|原文链接|出处|来源|参考来源|官网|link|links|url|source|sources)"
    r"\s*(?:呢|吗|呀|啊|一下|发我|给我)?[?？!！。]*$",
    re.IGNORECASE,
)
# 排除讨论用户自贴链接的非索要场景（如「这个链接打不开」「帮我看下这个链接」）
_ABOUT_PROVIDED_LINK_RE = re.compile(
    r"(?:这个|这条|上面这个|这几个)(?:链接|网址|url)(?:是|怎么|打不开|挂了|什么意思|讲的什么|帮我看|看看)",
    re.IGNORECASE,
)


def detect_link_intent(user_text: str) -> LinkIntent:
    """根据当前用户本轮提问正文判断对方是否明确索要链接或出处。

    仅应传入用户自己的发言正文，不含被引用消息或群聊历史记录。
    """
    text = user_text.strip()
    if not text:
        return "default"
    if _NO_LINK_RE.search(text):
        return "default"
    if _SHORT_LINK_QUERY_RE.fullmatch(text):
        return "explicit_links"
    if _ASK_LINK_BEFORE_RE.search(text) or _ASK_LINK_AFTER_RE.search(text):
        # 若只是问「帮我看下这个链接是什么意思」且没有同时索要出处/原链接，不误判
        if _ABOUT_PROVIDED_LINK_RE.search(text) and not re.search(
            r"(?:出处|来源|原链接|原文链接|官网|发我|给我|贴一下|发出来)", text
        ):
            return "default"
        return "explicit_links"
    return "default"


@dataclass(frozen=True)
class AnswerSourceEntry:
    """一次逻辑回答关联的全部结构化网页来源。"""

    answer_id: int
    scope_key: ScopeKey
    created_at: float
    summary: str
    sources: tuple[ExtractedSource, ...]
    msg_ids: tuple[str, ...] = ()
    seqs: tuple[int, ...] = ()


class SourceStore:
    """按会话隔离的回答来源缓存（内存 LRU + TTL）。"""

    def __init__(self, *, max_answers: int = MAX_ANSWERS, ttl: float = TTL) -> None:
        self._max_answers = max_answers
        self._ttl = ttl
        self._next_id = 1
        self._entries: OrderedDict[int, AnswerSourceEntry] = OrderedDict()
        self._by_msg_id: dict[tuple[ScopeKey, str], int] = {}
        self._by_seq: dict[tuple[ScopeKey, int], int] = {}

    def _evict_expired(self, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        expired_ids = [
            aid
            for aid, entry in self._entries.items()
            if current - entry.created_at > self._ttl
        ]
        for aid in expired_ids:
            self._remove(aid)

    def _remove(self, answer_id: int) -> None:
        entry = self._entries.pop(answer_id, None)
        if entry is None:
            return
        for mid in entry.msg_ids:
            if self._by_msg_id.get((entry.scope_key, mid)) == answer_id:
                del self._by_msg_id[(entry.scope_key, mid)]
        for seq in entry.seqs:
            if self._by_seq.get((entry.scope_key, seq)) == answer_id:
                del self._by_seq[(entry.scope_key, seq)]

    def save(
        self,
        scope_key: ScopeKey,
        summary: str,
        sources: Sequence[ExtractedSource],
        *,
        msg_ids: Sequence[str] = (),
        seqs: Sequence[int] = (),
    ) -> AnswerSourceEntry | None:
        """登记一次成功发出回答的来源集合；无来源时不占位。"""
        clean_sources = tuple(src for src in sources if src.url.startswith("http"))
        if not clean_sources:
            return None

        now = time.monotonic()
        self._evict_expired(now)

        answer_id = self._next_id
        self._next_id += 1
        clean_msg_ids = tuple(dict.fromkeys(mid for mid in msg_ids if mid))
        clean_seqs = tuple(dict.fromkeys(seq for seq in seqs if seq > 0))
        entry = AnswerSourceEntry(
            answer_id=answer_id,
            scope_key=scope_key,
            created_at=now,
            summary=" ".join(summary.split())[:160],
            sources=clean_sources,
            msg_ids=clean_msg_ids,
            seqs=clean_seqs,
        )
        self._entries[answer_id] = entry
        self._entries.move_to_end(answer_id)
        for mid in clean_msg_ids:
            self._by_msg_id[(scope_key, mid)] = answer_id
        for seq in clean_seqs:
            self._by_seq[(scope_key, seq)] = answer_id

        while len(self._entries) > self._max_answers:
            oldest_id = next(iter(self._entries))
            self._remove(oldest_id)

        return entry

    def find_by_msg_id(
        self, scope_key: ScopeKey, msg_id: str
    ) -> AnswerSourceEntry | None:
        if not msg_id:
            return None
        self._evict_expired()
        aid = self._by_msg_id.get((scope_key, msg_id))
        if aid is None:
            return None
        entry = self._entries.get(aid)
        if entry is not None:
            self._entries.move_to_end(aid)
        return entry

    def find_by_seq(self, scope_key: ScopeKey, seq: int) -> AnswerSourceEntry | None:
        if seq <= 0:
            return None
        self._evict_expired()
        aid = self._by_seq.get((scope_key, seq))
        if aid is None:
            return None
        entry = self._entries.get(aid)
        if entry is not None:
            self._entries.move_to_end(aid)
        return entry

    def recent(self, scope_key: ScopeKey, limit: int = 5) -> list[AnswerSourceEntry]:
        """返回本会话最近带来源的回答，最新的在前。"""
        self._evict_expired()
        matched = [
            entry
            for entry in reversed(self._entries.values())
            if entry.scope_key == scope_key
        ]
        return matched[: max(1, limit)]

    def search(
        self, scope_key: ScopeKey, query: str, limit: int = 3
    ) -> list[AnswerSourceEntry]:
        """按关键词在本会话的回答摘要、来源标题与站点中查找。"""
        needle = query.strip().casefold()
        if not needle:
            return self.recent(scope_key, limit=limit)
        self._evict_expired()
        hits: list[AnswerSourceEntry] = []
        for entry in reversed(self._entries.values()):
            if entry.scope_key != scope_key:
                continue
            haystack_parts = [entry.summary]
            for src in entry.sources:
                haystack_parts.extend((src.title, src.site, src.url))
            if needle in " ".join(haystack_parts).casefold():
                hits.append(entry)
                if len(hits) >= max(1, limit):
                    break
        return hits

    def register(
        self,
        agent: Agent[Any, Any],
        *,
        scope_key: ScopeKey,
        reply_id: str = "",
    ) -> None:
        """为 SuperAgent 注册按需取回历史回答出处的只读工具。"""

        @agent.tool_plain
        async def get_answer_sources(
            message_seq: int | None = None,
            query: str = "",
        ) -> str:
            """取回你之前回答所依据的准确网页来源与原始链接。

            当群友问「链接发一下」「出处是什么」「刚才那篇新闻/论文的地址」时调用，
            不要凭记忆手敲超长链接。

            Args:
                message_seq: 可选，聊天记录中你那条回答开头的 #编号（例如 353）。
                query: 可选，话题关键词（如「杭州」「论文」），用于没点引用时匹配。
            """
            entries: list[AnswerSourceEntry] = []
            if message_seq is not None:
                if hit := self.find_by_seq(scope_key, message_seq):
                    entries = [hit]
                else:
                    return (
                        f"没有找到 #{message_seq} 对应的来源记录"
                        "（那条消息可能没有联网检索来源，或缓存已过期）。"
                    )
            elif not query.strip() and reply_id:
                if hit := self.find_by_msg_id(scope_key, reply_id):
                    entries = [hit]

            if not entries:
                entries = (
                    self.search(scope_key, query, limit=3)
                    if query.strip()
                    else self.recent(scope_key, limit=3)
                )

            if not entries:
                return (
                    "本群最近的回答里没有缓存的网页来源（可能未联网搜索或记录已过期），"
                    "如果用户需要链接可以说明原因或重新联网查找。"
                )

            blocks: list[str] = []
            origin_label = {
                "cited": "正文引用",
                "explicit": "回答链接",
                "consulted": "检索查阅",
            }
            for entry in entries:
                seq_hint = (
                    " / ".join(f"#{s}" for s in entry.seqs) if entry.seqs else "无编号"
                )
                lines = [f"【回答 {seq_hint}】摘要：{entry.summary}"]
                for idx, src in enumerate(entry.sources, 1):
                    clean_url = strip_tracking_utm(src.url)
                    tag = origin_label.get(src.origin, src.origin)
                    title = src.title or src.site
                    lines.append(f"  {idx}. [{tag}] {title}\n     {clean_url}")
                blocks.append("\n".join(lines))

            return (
                "\n\n".join(blocks)
                + "\n\n请只挑选与用户问题对应的准确链接原样发出（每个链接单独占一行）。"
                "如果存在多条不同话题的回答且不确定对方指哪一条，先简短确认。"
            )


source_store = SourceStore()
"""全局回答来源缓存"""
