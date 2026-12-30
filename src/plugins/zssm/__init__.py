"""这是什么？问一下！用 ai 来解释群友发送的「未知」内容，并支持链接中文卡片渲染。

迁移自 nonebot-plugin-zssm (https://github.com/djkcyl/nonebot-plugin-zssm)
原作者 djkcyl，MIT License。
模型调用已改为基于 pydantic-ai 的统一封装（src/providers/llm），
浏览器由 src/providers/playwright 提供。
"""

from nonebot import require
from nonebot.plugin import PluginMetadata, inherit_supported_adapters

require("nonebot_plugin_alconna")
require("nonebot_plugin_htmlrender")

from .config import Config

__plugin_meta__ = PluginMetadata(
    name="zssm",
    description="这是什么？问一下！用 ai 解释群友「未知」内容，并渲染链接中文卡片",
    usage=(
        "对着任意你不懂的内容发送「zssm」即可；"
        "发送「zskp <链接>」（别名 kkt / zcard）或回复带链接消息发「zskp」生成卡片"
    ),
    type="application",
    config=Config,
    supported_adapters=inherit_supported_adapters("nonebot_plugin_alconna"),
)


from . import card_handle as card_handle
from . import handle as handle
