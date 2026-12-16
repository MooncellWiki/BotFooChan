"""统一 SuperAgent 对话与 Wiki 辅助编辑入口。

整合了：
- 群聊对话、群友长期记忆与日常推荐（原 what2eat / nbnhhsh）
- Mooncell (fgo.wiki) 与 PRTS (prts.wiki) 双层 SuperAgent 协作
  （后台 Worker 查证/起草 + 管理员审批写入）
- FGO 服务器状态查询（原 /服务器状态，定时维护推送继续后台运行）
"""

from typing import Literal, cast

from nonebot import logger, on_message, require
from nonebot.adapters import Bot, Event
from nonebot.plugin import PluginMetadata, inherit_supported_adapters
from nonebot.typing import T_State

require("nonebot_plugin_alconna")
require("nonebot_plugin_localstore")
require("nonebot_plugin_htmlrender")
from nonebot_plugin_alconna import UniMsg

from . import admin as admin
from . import commands as commands
from . import handler as handler
from .config import Config, current_model
from .rule import TRIGGER_KIND_KEY, WAKE_WORD_KEY, should_reply

__plugin_meta__ = PluginMetadata(
    name="群聊对话与 Wiki 助手",
    description=(
        "统一自然语言入口：群聊对话、Mooncell/PRTS 异步查证与草稿审批、"
        "FGO 数据查询、缩写查询与记忆管理"
    ),
    usage=(
        "@ 我、回复我的消息或喊昵称唤醒词即可，可以带图；"
        "直接用自然语言查 FGO 服务器状态、缩写，"
        "或委派 Mooncell/PRTS 词条查证与起草任务\n"
        "保留快捷命令（无需 @）：/hhsh(/好好说话|/人话)、/服务器状态 国服|日服、"
        "今天吃什么/喝什么\n"
        "管理员可直接引用 Diff 审阅图回复「批准」写入 Wiki；"
        "管理指令见 /llm、/wiki、/维护推送"
    ),
    type="application",
    config=Config,
    supported_adapters=inherit_supported_adapters("nonebot_plugin_alconna"),
)

# 排在最末兜底：显式斜杠命令、zssm、bili_parser、dicer 等插件跑过就不重复接话
chat = on_message(rule=should_reply, priority=99, block=True)


@chat.handle()
async def _(bot: Bot, event: Event, msg: UniMsg, state: T_State) -> None:
    trigger_kind = cast(
        'Literal["direct", "nickname"]', state.get(TRIGGER_KIND_KEY, "direct")
    )
    wake_word = str(state.get(WAKE_WORD_KEY, ""))
    await handler.handle(
        bot, event, msg, trigger_kind=trigger_kind, wake_word=wake_word
    )


if not current_model():
    logger.warning("未配置 CHAT__MODEL，群聊对话插件不会响应 @")
