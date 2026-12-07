"""基于 pydantic-ai 的统一 LLM 调用封装 provider。

项目内插件的模型调用统一通过本 provider 创建 Agent：

- DeepSeek 官方默认走 Anthropic Messages（``/anthropic/v1/messages``）
- 其他服务默认走 Chat Completions，也可显式配置 Responses 或 Anthropic Messages

三种协议都能传图片（模型本身支持的前提下）。内置联网搜索可用于支持搜索工具的
Anthropic 和 Responses 端点。

服务商与模型的注册方式见 :mod:`.config`。
"""

from collections.abc import Generator, Sequence
from contextlib import contextmanager
import re
import time
from typing import Any

import httpx2
from nonebot import logger
from pydantic_ai import Agent
from pydantic_ai.agent import AgentRunResult
from pydantic_ai.capabilities import AbstractCapability, NativeTool
from pydantic_ai.messages import ModelMessage, ModelResponse, ThinkingPart
from pydantic_ai.models import Model
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.native_tools import WebSearchTool
from pydantic_ai.output import OutputSpec
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RunUsage

from src.providers.settings import on_change

from .config import ApiType as ApiType
from .config import Config as Config
from .config import ModelEndpoint as ModelEndpoint
from .config import list_models as list_models
from .config import llm_config as llm_config
from .config import require_endpoint as require_endpoint
from .config import resolve_endpoint as resolve_endpoint
from .records import RecordingCapability

_model_cache: dict[tuple[str, str, str | None, ApiType, str | None, bool], Model] = {}


@on_change("llm")
def _clear_model_cache(_old: object, _new: object) -> None:
    # 换了 Key 或地址后旧的 Model 还带着旧 provider，缓存键里虽有这些字段，
    # 删掉的服务商对应的 Model 却会一直留着
    _model_cache.clear()


def get_model(endpoint: ModelEndpoint, *, web_search: bool = False) -> Model:
    """按端点构建（并缓存）pydantic-ai Model"""
    api_type = endpoint.resolved_api_type
    # Responses 的 Web Search 与 JSON mode 冲突。PromptedOutput 仍会提示模型返回
    # JSON，并在本地解析校验。单独缓存该 profile，避免影响同一模型未启用搜索的请求。
    disable_json_mode = web_search and api_type == "responses"
    key = (
        endpoint.name,
        endpoint.base_url,
        endpoint.api_key,
        api_type,
        endpoint.proxy,
        disable_json_mode,
    )
    if cached := _model_cache.get(key):
        return cached

    # anthropic SDK 1.x 换成了 httpx2，给它旧版 httpx 的客户端会在构造 provider 时
    # 直接 TypeError；openai 系 provider 两种都认，统一用 httpx2
    http_client = httpx2.AsyncClient(proxy=endpoint.proxy) if endpoint.proxy else None
    model: Model
    if api_type == "anthropic":
        model = AnthropicModel(
            endpoint.name,
            provider=AnthropicProvider(
                base_url=endpoint.resolved_base_url,
                api_key=endpoint.api_key,
                http_client=http_client,
            ),
        )
    elif endpoint.is_deepseek_official:
        model = OpenAIChatModel(
            endpoint.name,
            provider=DeepSeekProvider(
                api_key=endpoint.api_key, http_client=http_client
            ),
        )
    else:
        model_cls = OpenAIResponsesModel if api_type == "responses" else OpenAIChatModel
        model = model_cls(
            endpoint.name,
            profile={"supports_json_object_output": False}
            if disable_json_mode
            else None,
            provider=OpenAIProvider(
                base_url=endpoint.base_url,
                api_key=endpoint.api_key,
                http_client=http_client,
            ),
        )

    _model_cache[key] = model
    return model


def create_agent[OutputT](
    endpoint: ModelEndpoint,
    *,
    instructions: str | None = None,
    output_type: OutputSpec[OutputT] = str,
    settings: ModelSettings | None = None,
    retries: int = 1,
    web_search: bool = False,
    task: str | None = None,
) -> Agent[None, OutputT]:
    """按端点创建 pydantic-ai Agent。

    每次运行都会记一条调用记录（见 :mod:`.records`）；task 是记录里的功能名，
    缺省时取发起调用的插件名，不在事件处理里调用时最好传上。

    web_search 为支持的端点挂载服务商内置工具，搜索在服务端执行。
    """
    search_enabled = web_search and endpoint.supports_web_search
    capabilities: list[AbstractCapability[Any]] = [
        RecordingCapability(endpoint, task=task, web_search=search_enabled)
    ]
    if search_enabled:
        capabilities.append(NativeTool(WebSearchTool()))
    elif web_search:
        logger.warning(
            f"模型 {endpoint.name} 走 {endpoint.resolved_api_type} 协议时"
            "不支持内置联网搜索，已忽略"
        )
    return Agent(
        get_model(endpoint, web_search=search_enabled),
        instructions=instructions,
        output_type=output_type,
        model_settings=settings,
        retries=retries,
        capabilities=capabilities,
    )


_THINK_BLOCK = re.compile(r"<think>(.*?)</think>", re.DOTALL)


def thinking_text(part: ThinkingPart) -> str:
    """取出一个思维链片段的文本。

    部分 Responses 调用只返回明文 reasoning_text，pydantic-ai 将其存到
    ``provider_details["raw_content"]``。保留回退以兼容已有调用记录。
    """
    if part.content:
        return part.content
    raw = (part.provider_details or {}).get("raw_content")
    if isinstance(raw, list):
        return "\n".join(str(chunk) for chunk in raw if chunk)
    return ""


def extract_thinking(messages: Sequence[ModelMessage]) -> str:
    """收集模型响应中的思维链内容"""
    chunks = [
        text
        for message in messages
        if isinstance(message, ModelResponse)
        for part in message.parts
        if isinstance(part, ThinkingPart) and (text := thinking_text(part))
    ]
    return "\n".join(chunks)


def split_inline_thinking(text: str) -> tuple[str, str]:
    """分离正文中内联的 <think> 标签（部分中转服务不单独拆分思维链）"""
    thinking = "\n".join(
        block.strip() for block in _THINK_BLOCK.findall(text) if block.strip()
    )
    content = _THINK_BLOCK.sub("", text).strip()
    return content, thinking


def extract_content_and_thinking(result: AgentRunResult[str]) -> tuple[str, str]:
    """从一次运行结果中提取正文与思维链"""
    content, inline_thinking = split_inline_thinking(result.output)
    thinking = extract_thinking(result.new_messages()) or inline_thinking
    return content, thinking


class UsageTracker:
    """按模型累计一次处理流程中的 token 消耗，并统计总用时与各阶段用时

    渲染结果形如::

        --- 12.3s
        读取链接 3.1s ×2
        生成回答 8.0s
        deepseek-v4-flash  I:1966 O:383 A:2349 C:1152

    阶段后的 ×N 为该阶段执行的次数（多次读取、失败重试），只执行一次时省略；
    I 为输入、O 为输出、A 为合计、C 为命中缓存的输入 token。
    """

    def __init__(self) -> None:
        self.started_at = time.perf_counter()
        self.usages: dict[str, RunUsage] = {}
        self.stages: dict[str, tuple[float, int]] = {}
        """阶段名 -> (累计耗时, 次数)，按首次进入的顺序排列"""

    def record(self, model: str, result: AgentRunResult[Any]) -> None:
        """记录一次模型调用的用量"""
        self.usages.setdefault(model, RunUsage()).incr(result.usage)

    @contextmanager
    def stage(self, name: str) -> Generator[None]:
        """统计一个阶段的耗时，同名阶段累加；阶段内抛异常也照样计入"""
        started_at = time.perf_counter()
        try:
            yield
        finally:
            elapsed, count = self.stages.get(name, (0.0, 0))
            self.stages[name] = (
                elapsed + time.perf_counter() - started_at,
                count + 1,
            )

    @property
    def elapsed(self) -> float:
        """从创建到当前的耗时（秒）"""
        return time.perf_counter() - self.started_at

    def render(self) -> str:
        """渲染用时、各阶段用时与各模型的 token 统计"""
        lines = [f"--- {self.elapsed:.1f}s"]
        for name, (elapsed, count) in self.stages.items():
            lines.append(f"{name} {elapsed:.1f}s" + (f" ×{count}" if count > 1 else ""))
        for model, usage in self.usages.items():
            stats = [
                f"I:{usage.input_tokens}",
                f"O:{usage.output_tokens}",
                f"A:{usage.total_tokens}",
            ]
            if usage.cache_read_tokens:
                stats.append(f"C:{usage.cache_read_tokens}")
            lines.append(f"{model}  {' '.join(stats)}")
        return "\n".join(lines)
