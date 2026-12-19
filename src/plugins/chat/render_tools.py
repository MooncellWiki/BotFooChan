"""按需将复杂排版/超长内容折叠成图片卡片的工具（参考 YggdrasilBot）。

默认聊天回答一律走可复制的分段纯文本，不再因为超过 200 字或出现列表/联网来源就整段转图。
只有真正需要表格、数学公式、大段结构化对照或群友点名要卡片时，才由模型主动调用
``render_markdown`` 生成 ``card#N`` 卡片；正文仍保持简短纯文本，方便群友复制信息。
"""

from dataclasses import dataclass
from typing import Any

from nonebot import logger
from pydantic_ai import Agent, ModelRetry

from src.providers.llm.chat import render_markdown_card
from src.providers.llm.text import strip_markdown

TOOL_NAMES = frozenset({"render_markdown"})
"""排版回答时隐藏该工具调用，不额外渲染工具卡片"""

MAX_CARDS = 3
"""单轮回答最多生成的折叠图片卡片张数"""
MAX_MARKDOWN_CHARS = 12000
"""单张卡片允许渲染的最大 Markdown 字符数"""


@dataclass(frozen=True)
class RenderedCard:
    """一次 ``render_markdown`` 工具调用产出的图片卡片。"""

    handle: str
    caption: str
    markdown: str
    data: bytes

    def record_text(self) -> str:
        """写入聊天记录缓冲时的可读摘要，便于后续引用该图时仍能看懂内容。"""
        head = f"[图片卡片：{self.caption}]" if self.caption else "[图片卡片]"
        preview = " ".join(strip_markdown(self.markdown).split())[:180]
        return f"{head} {preview}".strip() if preview else head


class CardRegistry:
    """单轮 SuperAgent 对话内的按需折叠卡片登记表。"""

    def __init__(self) -> None:
        self._cards: dict[str, RenderedCard] = {}

    def __bool__(self) -> bool:
        return bool(self._cards)

    def get(self, handle: str) -> RenderedCard | None:
        return self._cards.get(handle)

    def all(self) -> list[RenderedCard]:
        return list(self._cards.values())

    def register(self, agent: Agent[Any, Any]) -> None:
        """把按需折叠卡片工具挂到对话 Agent 上（仅在开启 ``render_image`` 时调用）。"""

        @agent.tool_plain
        async def render_markdown(markdown: str, caption: str = "") -> str:
            """把需要复杂排版或过长的内容折叠成 GitHub 风格 Markdown 图片卡片。

            支持 GFM 表格、语法高亮代码块、KaTeX 数学公式（$...$ / $$...$$）、
            任务列表与引用块。

            只在真正需要时调用：
            - 多列对比表、复杂数据对照；
            - 复杂数学公式；
            - 很长的结构化说明/大段代码/长清单（发纯文本会刷屏，适合折叠成图）；
            - 群友明确要求「发图 / 做成卡片 / 折叠成图」。

            不要在普通问答、简短列表，或群友需要直接复制的命令/链接/Wikitext
            片段上调用本工具——那些请直接用纯文本分段回复。

            Args:
                markdown: 要渲染成图片的 Markdown 正文。
                caption: 可选的简短卡片标题（≤24 字）。
            """
            source = markdown.strip()
            if not source:
                raise ModelRetry("要渲染的 markdown 内容为空，请传入具体内容")
            if len(source) > MAX_MARKDOWN_CHARS:
                raise ModelRetry(
                    f"markdown 内容过长（{len(source)} 字，上限 "
                    f"{MAX_MARKDOWN_CHARS} 字），请精简后重试"
                )
            if len(self._cards) >= MAX_CARDS:
                raise ModelRetry(
                    f"单次回复最多生成 {MAX_CARDS} 张图片卡片，请直接引用已生成的 "
                    f"{'、'.join(self._cards)}"
                )

            title = caption.strip()[:40]
            try:
                rendered = await render_markdown_card(source, title=title)
            except Exception as e:
                logger.opt(exception=e).warning("render_markdown 渲染失败")
                return (
                    f"图片卡片渲染失败（{e}），请改用简洁纯文本分段回答，"
                    "不要再重复尝试渲染。"
                )

            handle = f"card#{len(self._cards) + 1}"
            self._cards[handle] = RenderedCard(
                handle=handle,
                caption=title,
                markdown=source,
                data=rendered.data,
            )
            label = f"「{title}」" if title else "（无标题）"
            return (
                f"已生成折叠图片 {handle}{label}。"
                f"可在最终回复中单独一行写 [{handle}] 指定插图位置"
                "（不写也会自动附在回复末尾）；若重画了新卡片，只在正文引用新版句柄即可。"
                "正文请只用简短纯文本说结论和需要方便复制的关键信息，不要把图里的长内容再抄一遍。"
            )
