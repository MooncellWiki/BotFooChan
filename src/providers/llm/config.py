"""LLM 中央配置：服务商与模型注册表。

- 服务商注册表：``名称 -> {base_url, api_key, ...}``，Key 只配置一次
- 模型注册表：``别名 -> "服务商:模型名"``（或对象形式以覆写协议等字段）

两张表存在数据库里（配置段 ``llm``，见 :mod:`src.providers.settings`），在管理后台的
「模型」页维护；库里还没有时用 .env 的 ``LLM__PROVIDERS`` / ``LLM__MODELS`` 初始化。

插件配置中的模型引用既可以是注册表别名，也可以直接写 ``服务商:模型名``。
"""

from typing import Literal

import httpx
from nonebot import get_plugin_config, logger
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.providers.settings import register

DEEPSEEK_OFFICIAL_HOST = "api.deepseek.com"
DEEPSEEK_ANTHROPIC_PATH = "/anthropic"

ApiType = Literal["responses", "chat", "anthropic"]


_DEEPSEEK_FLASH = ("deepseek-flash", "deepseek-v4-flash")
"""Flash 系模型名前缀。

``deepseek-flash`` 即 DeepSeek-V4.1-Flash；旧名 ``deepseek-v4-flash`` /
``deepseek-v4-flash-vision-exp`` 已下线，请求同样由它承接，因此一并算进来。
"""


def _deepseek_supports_responses(model_name: str) -> bool:
    """DeepSeek 官方开放了 Responses API 的模型：Flash 系与 ``deepseek-v4-pro``。

    官方文档仍写着只有 ``deepseek-flash`` 支持，但 2026-09-13 实测 v4-pro 调
    /responses 返回 200，响应里回显的 model 也是它自己，并非被悄悄转给了 Flash。
    未列入的模型回落到 chat completions。
    见 https://api-docs.deepseek.com/zh-cn/guides/responses_api
    """
    return model_name.startswith((*_DEEPSEEK_FLASH, "deepseek-v4-pro"))


def _deepseek_supports_vision(model_name: str) -> bool:
    """DeepSeek 官方接受图片输入的模型：只有原生多模态的 Flash 系，v4-pro 不支持。

    见 https://api-docs.deepseek.com/zh-cn/guides/vision
    """
    return model_name.startswith(_DEEPSEEK_FLASH)


class ModelEndpoint(BaseModel):
    """描述一个可调用的模型端点（模型名 + 服务地址 + 鉴权）"""

    name: str
    """模型名称"""
    base_url: str = "https://api.deepseek.com"
    """OpenAI 兼容 API 地址"""
    api_key: str | None = None
    """API Key"""
    api_type: ApiType | None = None
    """调用协议；缺省时 DeepSeek 官方支持的模型走 Responses，其余走 chat completions"""
    vision: bool | None = None
    """是否接受图片输入；缺省时按 DeepSeek 官方的模型能力推断"""
    proxy: str | None = None
    """代理地址"""
    alias: str | None = None
    """模型注册表里的别名；直接写 ``服务商:模型名`` 引用的为 None"""
    provider: str | None = None
    """服务商注册表里的名称"""

    @property
    def is_deepseek_official(self) -> bool:
        return httpx.URL(self.base_url).host == DEEPSEEK_OFFICIAL_HOST

    @property
    def resolved_api_type(self) -> ApiType:
        if self.api_type:
            return self.api_type
        if self.is_deepseek_official and _deepseek_supports_responses(self.name):
            return "responses"
        return "chat"

    @property
    def supports_web_search(self) -> bool:
        """是否为这条路由挂载服务商内置的联网搜索工具。"""
        match self.resolved_api_type:
            case "anthropic":
                return True
            case "responses":
                return not self.is_deepseek_official or self.name in {
                    "deepseek-flash",
                    "deepseek-v4-pro",
                }
            case "chat":
                return False

    @property
    def supports_vision(self) -> bool:
        """是否接受图片输入。

        只有 DeepSeek 官方的模型能力可以从模型名推断出来，别家服务商一律按不支持
        处理，需要在注册表里显式写 ``vision: true`` 打开。
        """
        if self.vision is not None:
            return self.vision
        return self.is_deepseek_official and _deepseek_supports_vision(self.name)

    @property
    def resolved_base_url(self) -> str:
        """按协议解析实际请求地址（DeepSeek 官方的 Anthropic 端点在 /anthropic 下）"""
        if self.resolved_api_type != "anthropic" or not self.is_deepseek_official:
            return self.base_url
        url = httpx.URL(self.base_url)
        if url.path.rstrip("/").endswith(DEEPSEEK_ANTHROPIC_PATH):
            return self.base_url
        return str(url.copy_with(path=url.path.rstrip("/") + DEEPSEEK_ANTHROPIC_PATH))


class LLMProvider(BaseModel):
    """一个 OpenAI 兼容服务商（地址 + 鉴权），在服务商注册表中登记"""

    model_config = ConfigDict(use_attribute_docstrings=True)

    base_url: str
    """OpenAI 兼容 API 地址"""
    api_key: str | None = Field(default=None, json_schema_extra={"secret": True})
    """API Key"""
    api_type: ApiType | None = None
    """调用协议；缺省时 DeepSeek 官方支持的模型走 Responses，其余走 chat completions"""
    vision: bool | None = None
    """该服务商的模型是否接受图片输入；缺省时按 DeepSeek 官方的模型能力推断"""
    proxy: str | None = None
    """代理地址"""


class LLMModel(BaseModel):
    """注册表中的一个模型（服务商引用 + 模型名），在模型注册表中登记"""

    model_config = ConfigDict(use_attribute_docstrings=True)

    provider: str
    """服务商名称（服务商注册表中的键）"""
    name: str
    """模型名称"""
    api_type: ApiType | None = None
    """调用协议，覆写服务商级配置"""
    vision: bool | None = None
    """是否接受图片输入，覆写服务商级配置"""


def _parse_model_ref(ref: str) -> LLMModel:
    provider, sep, name = ref.partition(":")
    if not sep or not provider or not name:
        raise ValueError(f"模型引用 {ref!r} 应为 '服务商:模型名' 形式")
    return LLMModel(provider=provider, name=name)


class ScopedConfig(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    providers: dict[str, LLMProvider] = Field(default_factory=dict)
    """服务商注册表"""
    models: dict[str, LLMModel] = Field(default_factory=dict)
    """模型注册表；值支持 '服务商:模型名' 简写"""

    @field_validator("models", mode="before")
    @classmethod
    def _coerce_models(cls, value: object) -> object:
        if isinstance(value, dict):
            return {
                alias: _parse_model_ref(model) if isinstance(model, str) else model
                for alias, model in value.items()
            }
        return value


class Config(BaseModel):
    llm: ScopedConfig = Field(default_factory=ScopedConfig)
    """LLM Provider Config"""


llm_config = register(
    "llm",
    ScopedConfig,
    title="LLM 服务商与模型",
    description="服务商（地址和 API Key）与模型别名；各功能用哪个模型见「模型路由」",
    env=lambda: get_plugin_config(Config).llm,
)


def list_models() -> list[str]:
    """中央注册表中的全部模型别名"""
    return list(llm_config.models)


def resolve_endpoint(ref: str) -> ModelEndpoint | None:
    """将模型引用解析为端点。

    ref 为 LLM__MODELS 中的别名，或 ``服务商:模型名`` 形式的直接引用。
    引用无效或服务商未配置 API Key 时返回 None 并记录警告。
    """
    model = llm_config.models.get(ref)
    alias = ref if model is not None else None
    if model is None:
        if ":" not in ref:
            logger.warning(f"模型引用 {ref} 不在模型注册表中")
            return None
        model = _parse_model_ref(ref)

    provider = llm_config.providers.get(model.provider)
    if provider is None:
        logger.warning(
            f"模型 {ref} 引用的服务商 {model.provider} 未在服务商注册表中登记"
        )
        return None
    if not provider.api_key:
        logger.warning(f"服务商 {model.provider} 未配置 API Key")
        return None

    return ModelEndpoint(
        name=model.name,
        base_url=provider.base_url,
        api_key=provider.api_key,
        api_type=model.api_type or provider.api_type,
        vision=model.vision if model.vision is not None else provider.vision,
        proxy=provider.proxy,
        alias=alias,
        provider=model.provider,
    )


def require_endpoint(ref: str) -> ModelEndpoint:
    """同 resolve_endpoint，但解析失败时抛出 ValueError"""
    endpoint = resolve_endpoint(ref)
    if endpoint is None:
        raise ValueError(
            f"模型 {ref} 未正确配置，请检查管理后台「模型」页的服务商和模型"
        )
    return endpoint
