"""卡片翻译与轻量内容安全拦截（基于 ``src/providers/llm`` 的 pydantic-ai 封装）。"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
import re
import secrets
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from pydantic import BaseModel, Field
from pydantic_ai import BinaryContent, ModelRetry
from pydantic_ai.exceptions import ContentFilterError, UnexpectedModelBehavior
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelResponse,
    UserContent,
)
from pydantic_ai.settings import ModelSettings

from src.providers.llm import ModelEndpoint, UsageTracker, create_agent

from .content import SITE_NAMES, Content, Entry
from .models import Site

REQUEST_TIMEOUT = 120

# 国内已自带审核的站点，纯中文内容跳过模型调用零成本直出卡片；含外语仍走翻译
_MODERATED: frozenset[Site] = frozenset({"weibo", "xiaohongshu", "bilibili"})
_LINK = re.compile(r"https?://\S+|[@#][\w-]+")
_HAN = re.compile(r"[\u3400-\u9fff]")
_OTHER_SCRIPT = re.compile(r"[\u3040-\u30ff\uac00-\ud7af]")
_WORD = re.compile(r"[^\W\d_\u3040-\u9fff\uac00-\ud7af]+")


@cache
def _prompt_env() -> Environment:
    return Environment(
        loader=FileSystemLoader(Path(__file__).parent),
        autoescape=False,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )


def needs_model(content: Content) -> bool:
    """判断这张卡片是否需要调用模型（翻译或轻量安全判断）。"""
    if content.main.post.site not in _MODERATED:
        return True
    text = _LINK.sub(
        " ", " ".join(part.text for entry in content.entries() for part in entry.parts)
    )
    han = len(_HAN.findall(text))
    other = len(_OTHER_SCRIPT.findall(text))
    words = len(_WORD.findall(text))
    # 中文帖常夹杂少量英文产品名或玩梗的「の」，按比例放宽
    return words > han or other * 4 > han


class Translation(BaseModel):
    n: int = Field(description="段落编号")
    text: str = Field(description="中文译文；原文已经是中文或没有要翻译的文字时留空")


class Refused(BaseModel):
    post: int = Field(description="帖子编号")
    reason: str = Field(description="不翻译的原因，十几个字，不复述内容")


class CardTranslation(BaseModel):
    translations: list[Translation] = Field(default_factory=list)
    refused: list[Refused] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ProviderRefusal:
    category: str | None
    explanation: str | None


def _response_details(exc: UnexpectedModelBehavior) -> dict[str, Any] | None:
    try:
        messages = ModelMessagesTypeAdapter.validate_json(exc.body or "")
    except ValueError:
        return None
    last = messages[-1] if messages else None
    return (last.provider_details or {}) if isinstance(last, ModelResponse) else None


def detect_refusal(exc: BaseException) -> ProviderRefusal | None:
    """识别模型服务商安全分类器抛出的异常拦截。"""
    if not isinstance(exc, ContentFilterError):
        return None
    details = _response_details(exc) or {}
    category = details.get("refusal_category") or details.get("block_reason")
    explanation = details.get("refusal")
    return ProviderRefusal(
        str(category) if category else None,
        str(explanation) if explanation else None,
    )


def detect_filtered_messages(
    messages: Sequence[ModelMessage],
) -> ProviderRefusal | None:
    """检查模型正常返回的消息里是否带有服务商 ``content_filter`` 标记。"""
    for msg in reversed(messages):
        if isinstance(msg, ModelResponse) and msg.finish_reason == "content_filter":
            details = msg.provider_details or {}
            category = details.get("refusal_category") or details.get("block_reason")
            explanation = details.get("refusal")
            return ProviderRefusal(
                str(category) if category else None,
                str(explanation) if explanation else None,
            )
    return None


def _build_prompt(
    content: Content,
    pictures: Mapping[int, list[bytes]],
    gif_sheets: Mapping[int, list[bytes]],
    nonce: str,
    *,
    include_images: bool,
) -> list[UserContent]:
    blocks: list[str] = []
    n = 0
    for number, entry in enumerate(content.entries(), 1):
        lines: list[str] = []
        for part in entry.parts:
            n += 1
            lines.append(f"[{n}] {part.text}")
        body = "\n".join(lines).replace(nonce, "") or "（没有文字）"
        author = entry.post.who.replace(nonce, "")
        blocks.append(
            f"<帖子-{nonce}>\n帖子 {number}，作者 {author}\n{body}\n</帖子-{nonce}>"
        )
    prompt: list[UserContent] = ["\n\n".join(blocks)]
    if include_images:
        for number, shown in pictures.items():
            for picture in shown:
                prompt += [
                    f"帖子 {number} 的图：",
                    BinaryContent(picture, media_type="image/jpeg"),
                ]
        for number, sheets in gif_sheets.items():
            for sheet in sheets:
                prompt += [
                    f"帖子 {number} 的动图抽帧预览：",
                    BinaryContent(sheet, media_type="image/jpeg"),
                ]
    return prompt


def _unanswered(content: Content, answer: CardTranslation) -> list[int]:
    given = {t.n for t in answer.translations}
    refused = {r.post for r in answer.refused}
    entries = content.entries()
    # 被拒帖子的引用贴紧跟在它后面，一并隐藏无需给译文
    refused |= {
        n + 1
        for n, entry in enumerate(entries, 1)
        if n in refused and entry.quote is not None
    }
    missing: list[int] = []
    n = 0
    for number, entry in enumerate(entries, 1):
        for _ in entry.parts:
            n += 1
            if number not in refused and n not in given:
                missing.append(n)
    return missing


def _apply(content: Content, answer: CardTranslation) -> None:
    entries = content.entries()
    parts = [part for entry in entries for part in entry.parts]
    for t in answer.translations:
        if 0 < t.n <= len(parts):
            parts[t.n - 1].translation = t.text.strip()
    for r in answer.refused:
        if 0 < r.post <= len(entries):
            _withhold(
                entries[r.post - 1],
                f"模型拒绝翻译：{r.reason.strip() or '没有说明原因'}",
            )


def _withhold(entry: Entry, why: str) -> None:
    entry.withheld = why
    if entry.quote is not None:
        entry.quote.withheld = why


def _withhold_all(content: Content, told: ProviderRefusal) -> None:
    why = "被模型服务商的安全分类器拦截" + (
        f"（{told.category}）" if told.category else ""
    )
    for entry in content.entries():
        entry.withheld = why


async def translate(
    endpoint: ModelEndpoint,
    content: Content,
    pictures: Mapping[int, list[bytes]],
    tracker: UsageTracker,
    *,
    gif_sheets: Mapping[int, list[bytes]] | None = None,
) -> None:
    """原地填充 ``content`` 的译文或拦截原因（含模型拒绝与服务商分类器拦截）。"""
    nonce = secrets.token_hex(3)
    instructions = (
        _prompt_env()
        .get_template("translate_prompt.j2")
        .render(
            tag=f"帖子-{nonce}",
            site=SITE_NAMES[content.main.post.site],
        )
    )
    agent = create_agent(
        endpoint,
        instructions=instructions,
        output_type=CardTranslation,
        settings=ModelSettings(timeout=REQUEST_TIMEOUT),
        retries=2,
        task="zssm_card",
    )

    @agent.output_validator
    async def _complete(answer: CardTranslation) -> CardTranslation:
        if missing := _unanswered(content, answer):
            raise ModelRetry(
                f"漏了段落 {'、'.join(map(str, missing))}："
                "每段都要给一条，不用翻译的 text 留空"
            )
        return answer

    prompt = _build_prompt(
        content,
        pictures,
        gif_sheets or {},
        nonce,
        include_images=endpoint.supports_vision,
    )
    try:
        with tracker.stage("翻译卡片"):
            result = await agent.run(prompt)
    except Exception as exc:
        if (told := detect_refusal(exc)) is None:
            raise
        _withhold_all(content, told)
        return

    tracker.record(endpoint.name, result)
    # 即使服务商返回了可解析结果，只要 finish_reason 为 content_filter 仍按拦截处理
    if (filtered := detect_filtered_messages(result.new_messages())) is not None:
        _withhold_all(content, filtered)
        return
    _apply(content, result.output)
