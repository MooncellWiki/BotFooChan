"""MediaWiki 多站点配置：管理 Mooncell 与 PRTS 的凭据与写入边界。"""

from urllib.parse import quote

from nonebot import get_plugin_config
from pydantic import BaseModel, ConfigDict, Field

from src.providers.settings import register


class SiteConfig(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    name: str
    """站点展示名（如 Mooncell、PRTS）"""
    api_url: str
    """MediaWiki api.php 地址"""
    article_url_template: str = ""
    """页面链接模板，使用 ``{title}`` 作为标题占位符"""
    username: str = ""
    """BotPassword 用户名（如 ``BotFooChan@bot``）；留空时仅可只读查询"""
    password: str = Field(default="", json_schema_extra={"secret": True})
    """BotPassword 密码（存库时加密，永不暴露给模型）"""
    bot_flag: bool = True
    """提交编辑时是否携带 ``bot=1`` 标记"""
    sandbox_prefix: str = "User:BotFooChan/Draft/"
    """允许 Worker 未经审批写入的沙盒页前缀；留空则禁止自动写沙盒"""
    editable_namespaces: list[int] = Field(default_factory=lambda: [0, 2, 10, 14])
    """允许通过审批提交编辑的命名空间（0=主空间、2=User、10=Template、14=Category）"""
    protected_namespaces: list[int] = Field(default_factory=lambda: [8, 828])
    """受保护的高危命名空间（8=MediaWiki、828=Module），仅超管可批准写入"""
    maxlag: int = Field(default=5, ge=0)
    """MediaWiki maxlag 礼貌参数（秒），0 表示不传"""
    min_edit_interval: float = Field(default=2.0, ge=0.0)
    """同一站点两次写操作之间的最小间隔（秒）"""

    def page_url(self, title: str) -> str:
        encoded = quote(title.replace(" ", "_"), safe="/:")
        if self.article_url_template:
            return self.article_url_template.replace("{title}", encoded)
        base = self.api_url.removesuffix("/api.php").rstrip("/")
        return f"{base}/w/{encoded}"

    @property
    def has_credentials(self) -> bool:
        return bool(self.username.strip() and self.password.strip())


def _default_sites() -> dict[str, SiteConfig]:
    return {
        "mooncell": SiteConfig(
            name="Mooncell",
            api_url="https://fgo.wiki/api.php",
            article_url_template="https://fgo.wiki/w/{title}",
        ),
        "prts": SiteConfig(
            name="PRTS",
            api_url="https://prts.wiki/api.php",
            article_url_template="https://prts.wiki/w/{title}",
        ),
    }


class ScopedConfig(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    sites: dict[str, SiteConfig] = Field(default_factory=_default_sites)
    """按站点 key 注册的 MediaWiki 配置（默认内置 mooncell 与 prts）"""
    timeout: float = Field(default=30.0, gt=0)
    """HTTP 请求超时（秒）"""
    user_agent: str = (
        "BotFooChan/2.0 (https://github.com/MooncellWiki/BotFooChan; wiki-assistant)"
    )
    """遵守 MediaWiki 礼仪的自定义 User-Agent"""
    proxy: str | None = None
    """访问 Wiki 接口的可选 HTTP 代理"""


class Config(BaseModel):
    mediawiki: ScopedConfig = Field(default_factory=ScopedConfig)


mw_config = register(
    "mediawiki",
    ScopedConfig,
    title="MediaWiki 站点",
    description="Mooncell 与 PRTS 的接口地址、BotPassword 与命名空间边界",
    env=lambda: get_plugin_config(Config).mediawiki,
)
