"""SuperAgent 编排内核配置。"""

from typing import Literal

from nonebot import get_plugin_config
from pydantic import BaseModel, ConfigDict, Field

from src.providers.llm import ModelEndpoint, resolve_endpoint
from src.providers.settings import register

ThinkingLevel = Literal["off", "minimal", "low", "medium", "high", "xhigh"]


class PiInfraConfig(BaseModel):
    """基础设施级 Pi Sidecar 连接配置（始终从环境变量读取，类似 Playwright）。"""

    pi_runner_url: str | None = None
    """Pi Sidecar Runner HTTP 地址（如 ``http://pi:8099``）"""
    pi_runner_token: str | None = None
    """调用 Pi Sidecar Runner 的内部共享鉴权 Token"""
    pi_gateway_url: str = "http://nonebot:8086/internal/agent-runtime"
    """供 Pi 容器内 CLI 回调 BotFooChan 受控只读/草稿网关的内网地址"""


class ScopedConfig(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    worker_model: str | None = Field(
        default=None, json_schema_extra={"model_ref": True}
    )
    """Wiki Worker 使用的模型别名（推荐强推理模型）；留空时回退到对话模型"""
    pi_runner_url: str | None = None
    """可选覆盖环境变量 PI_RUNNER_URL 的 Pi Sidecar 地址"""
    pi_runner_token: str | None = Field(
        default=None, json_schema_extra={"secret": True}
    )
    """可选覆盖环境变量 PI_RUNNER_TOKEN 的 Sidecar 鉴权 Token"""
    pi_gateway_url: str | None = None
    """可选覆盖环境变量 PI_GATEWAY_URL 的内部网关回调地址"""
    pi_thinking: ThinkingLevel | None = None
    """Pi 推理强度（off / minimal / low / medium / high / xhigh）；留空使用模型默认"""
    pi_run_timeout: int = Field(default=900, ge=60, le=3600)
    """Pi 容器单轮执行最长超时（秒）"""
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


class Config(BaseModel):
    agent_runtime: ScopedConfig = Field(default_factory=ScopedConfig)


pi_infra = get_plugin_config(PiInfraConfig)

runtime_config = register(
    "agent_runtime",
    ScopedConfig,
    title="SuperAgent 编排",
    description="Wiki Worker（Pi 容器）模型、并发槽位与沙盒策略",
    env=lambda: get_plugin_config(Config).agent_runtime,
)


def resolved_pi_runner_url() -> str | None:
    raw = (runtime_config.pi_runner_url or pi_infra.pi_runner_url or "").strip()
    return raw.rstrip("/") if raw else None


def resolved_pi_runner_token() -> str | None:
    raw = (runtime_config.pi_runner_token or pi_infra.pi_runner_token or "").strip()
    return raw or None


def resolved_pi_gateway_url() -> str:
    raw = (runtime_config.pi_gateway_url or pi_infra.pi_gateway_url or "").strip()
    return (raw or "http://nonebot:8086/internal/agent-runtime").rstrip("/")


def resolve_worker_endpoint(fallback_model: str | None = None) -> ModelEndpoint | None:
    alias = runtime_config.worker_model or fallback_model
    return resolve_endpoint(alias) if alias else None
