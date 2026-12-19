from nonebot import get_plugin_config
from pydantic import BaseModel, ConfigDict, Field

from src.providers.settings import register


class ScopedConfig(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    size: int = Field(default=200, gt=0, json_schema_extra={"restart": True})
    """每个会话在内存里保留的消息条数，也是模型用工具最多能往前翻到的范围"""
    max_text_length: int = Field(default=300, gt=0)
    """单条消息进提示词时的截断长度（字符）"""
    cache_images: bool = True
    """收到群聊图片时后台异步下载到临时磁盘缓存，防止 QQ 图床链接过期后看不到历史图"""
    image_cache_max_mb: int = Field(default=150, ge=10, le=2048)
    """历史图片临时磁盘缓存上限（MB），超出后按最近最少使用自动清理"""
    max_view_images_per_call: int = Field(default=8, ge=1, le=20)
    """模型单次调用 view_image 最多查看几张历史图片"""
    max_view_images_per_run: int = Field(default=12, ge=1, le=30)
    """单次回答中模型通过 view_image 累计最多查看几张历史图片"""


class Config(BaseModel):
    chat_history: ScopedConfig = Field(default_factory=ScopedConfig)
    """Chat History Provider Config"""


history_config = register(
    "chat_history",
    ScopedConfig,
    title="会话消息缓冲",
    description="各插件共用的最近消息缓冲",
    env=lambda: get_plugin_config(Config).chat_history,
)
