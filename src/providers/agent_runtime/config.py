"""SuperAgent 编排内核配置。"""

from typing import Literal

from nonebot import get_plugin_config
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.settings import ModelSettings

from src.providers.llm import ModelEndpoint, resolve_endpoint
from src.providers.settings import register

WorkerBackend = Literal["auto", "codex", "pydantic_ai"]
ReasoningEffort = Literal["low", "medium", "high", "xhigh"]


class CodexInfraConfig(BaseModel):
    """基础设施级 Codex Sidecar 连接配置（始终从环境变量读取，类似 Playwright）。"""

    codex_runner_url: str | None = None
    """Codex Sidecar Runner HTTP 地址（如 ``http://codex:8099``）"""
    codex_runner_token: str | None = None
    """调用 Codex Sidecar Runner 的内部共享鉴权 Token"""
    codex_gateway_url: str = "http://nonebot:8086/internal/agent-runtime"
    """供 Codex 容器内 CLI 回调 BotFooChan 受控只读/草稿网关的内网地址"""


class ScopedConfig(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    worker_backend: WorkerBackend = "auto"
    """Worker 执行引擎：auto（配了 Codex Sidecar 时优先用容器）、codex 或 pydantic_ai"""
    worker_model: str | None = Field(
        default=None, json_schema_extra={"model_ref": True}
    )
    """Wiki Worker 使用的模型别名（推荐强推理模型）；留空时回退到对话模型"""
    worker_web_search: bool = False
    """Worker 是否启用服务商内置联网搜索"""
    worker_timeout: int = Field(default=180, gt=0)
    """Worker 单次模型请求超时（秒，pydantic_ai 模式使用）"""
    worker_max_tokens: int | None = Field(default=16384, gt=1)
    """Worker 单次输出的最大 token 数（pydantic_ai 模式使用）"""
    worker_temperature: float | None = Field(default=None, ge=0, le=2)
    """Worker 采样温度；留空不传（推理模型如 gpt-6.3 / o 系列不支持该参数）"""
    worker_request_limit: int = Field(default=25, ge=3, le=100)
    """单张工单单轮最多执行的模型步数（pydantic_ai 模式使用）"""
    codex_runner_url: str | None = None
    """可选覆盖环境变量 CODEX_RUNNER_URL 的 Codex Sidecar 地址"""
    codex_runner_token: str | None = Field(
        default=None, json_schema_extra={"secret": True}
    )
    """可选覆盖环境变量 CODEX_RUNNER_TOKEN 的 Sidecar 鉴权 Token"""
    codex_gateway_url: str | None = None
    """可选覆盖环境变量 CODEX_GATEWAY_URL 的内部网关回调地址"""
    codex_reasoning_effort: ReasoningEffort | None = None
    """Codex CLI 推理强度（low / medium / high / xhigh）；留空使用模型默认"""
    codex_run_timeout: int = Field(default=900, ge=60, le=3600)
    """Codex 容器单轮执行最长超时（秒）"""
    max_workers: int = Field(default=3, ge=1, le=16)
    """普通 Worker 并发槽位数（额外保留 1 个专供人工推进/重改的槽位）"""
    worker_stall_timeout_sec: int = Field(default=180, ge=30)
    """Worker 会话步进游标多久不动标记为「可能卡顿」（只提醒不打断）"""
    watchdog_interval_sec: int = Field(
        default=10, ge=3, json_schema_extra={"restart": True}
    )
    """Watchdog 独立巡检间隔（秒）"""
    default_wiki_enabled: bool = True
    """未单独配置工作区的会话是否默认开放 Wiki 只读查证与起草派单"""
    auto_sandbox_draft: bool = False
    """Worker 提交草稿时自动写入机器人沙盒页（需该站点配了凭据与沙盒前缀）"""
    worker_extra_prompt: str = Field(
        default="", json_schema_extra={"prompt": True, "multiline": True}
    )
    """追加在内置 Wiki Worker 干活准则之后的自定义规则"""

    def worker_model_settings(
        self, *, include_temperature: bool = True
    ) -> ModelSettings:
        settings = ModelSettings(timeout=self.worker_timeout)
        if include_temperature and self.worker_temperature is not None:
            settings["temperature"] = self.worker_temperature
        if self.worker_max_tokens is not None:
            settings["max_tokens"] = self.worker_max_tokens
        return settings


class Config(BaseModel):
    agent_runtime: ScopedConfig = Field(default_factory=ScopedConfig)


codex_infra = get_plugin_config(CodexInfraConfig)

runtime_config = register(
    "agent_runtime",
    ScopedConfig,
    title="SuperAgent 编排",
    description="Wiki Worker 执行引擎（Codex 容器 / 内置）、模型、并发槽位与沙盒策略",
    env=lambda: get_plugin_config(Config).agent_runtime,
)


def resolved_codex_runner_url() -> str | None:
    raw = (
        runtime_config.codex_runner_url or codex_infra.codex_runner_url or ""
    ).strip()
    return raw.rstrip("/") if raw else None


def resolved_codex_runner_token() -> str | None:
    raw = (
        runtime_config.codex_runner_token or codex_infra.codex_runner_token or ""
    ).strip()
    return raw or None


def resolved_codex_gateway_url() -> str:
    raw = (
        runtime_config.codex_gateway_url or codex_infra.codex_gateway_url or ""
    ).strip()
    return (raw or "http://nonebot:8086/internal/agent-runtime").rstrip("/")


def use_codex_backend() -> bool:
    backend = runtime_config.worker_backend
    if backend == "pydantic_ai":
        return False
    if backend == "codex":
        return True
    return resolved_codex_runner_url() is not None


def resolve_worker_endpoint(fallback_model: str | None = None) -> ModelEndpoint | None:
    alias = runtime_config.worker_model or fallback_model
    return resolve_endpoint(alias) if alias else None
