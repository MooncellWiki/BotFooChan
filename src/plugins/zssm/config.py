from nonebot import get_plugin_config
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.providers.settings import register


class Config(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    zssm_ai_model: str | None = Field(
        default=None, json_schema_extra={"model_ref": True}
    )
    """模型引用：模型注册表里的别名，或 '服务商:模型名'。
    图片直接交给它看，所以要选支持图片输入的模型（DeepSeek 官方只有 Flash 系）"""
    zssm_card_model: str | None = Field(
        default=None, json_schema_extra={"model_ref": True}
    )
    """链接卡片（zskp）翻译与内容判断用的模型引用；留空时复用 zssm_ai_model"""
    zssm_ai_web_search: bool = False
    """启用服务商内置的联网搜索（需模型与调用协议支持，见 providers.llm）"""
    zssm_context_size: int = Field(default=8, ge=0)
    """预先附带的、被解释消息之前的聊天记录条数；更早的由模型用工具自己翻，0 为不附带"""

    zssm_card_proxy: str | None = Field(
        default=None, json_schema_extra={"secret": True}
    )
    """拉取链接卡片与 X 帖子（及配图）时使用的代理地址（支持 http/https/socks5）；
    留空时回退到 BROWSER_PROXY。配置代理时请确保代理端自身具备内网出口隔离"""
    zssm_x_bearer_token: str | None = Field(
        default=None, json_schema_extra={"secret": True}
    )
    """可选的 X API v2 Bearer Token；默认走免 Key 的 FxTwitter，失败时才回退官方 API"""
    zssm_card_watermark: str = ""
    """链接卡片底部「由 xxx 渲染」署名；留空时自动取机器人名称（NICKNAME）"""
    zssm_card_send_gif: bool = True
    """帖子包含 X 动图（GIF）时，自动将 mp4 转为循环 GIF 补发一条图片消息"""

    zssm_pdf_max_size: int = 10 * 1024 * 1024
    """PDF 的最大体积（字节），默认 10MB"""
    zssm_pdf_max_pages: int = 50
    """PDF 最多处理多少页"""
    zssm_pdf_max_chars: int = 300000
    """PDF 正文的最大字符数"""

    zssm_web_max_chars: int = 30000
    """网页正文的最大字符数；inner_text 连导航栏页脚一起抓，不截断能把上下文撑爆"""

    @field_validator("zssm_card_watermark", mode="before")
    @classmethod
    def _empty_watermark(cls, value: object) -> object:
        return "" if value is None else value

    @field_validator("zssm_card_proxy", "zssm_x_bearer_token", mode="before")
    @classmethod
    def _none_when_blank(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value


plugin_config = register(
    "zssm",
    Config,
    title="zssm（这是什么）",
    description="用 AI 解释群友发的「未知」内容，并支持链接中文卡片渲染",
    env=lambda: get_plugin_config(Config),
)
