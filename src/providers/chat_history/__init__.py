"""会话消息记录 provider。

光看触发命令的那一句话经常不知所云——「这个怎么搞」指的是上面哪条得看上下文。
这里用一个全局的 ``on_message`` 钩子把每个会话最近的消息记在内存里（见
:mod:`.buffer`），消息里的图片则后台异步规整后落盘临时缓存（见 :mod:`.images`），
供各插件拼上下文和按需看图：

- 通用对话与 zssm 都用 :class:`.window.HistoryWindow`：预先给最近几条，
  不够再由模型用工具自己往前翻或按句柄查看历史原图
"""

from nonebot import get_driver, logger, on_message, require
from nonebot.adapters import Bot, Event
from nonebot.utils import run_sync

require("nonebot_plugin_alconna")
require("nonebot_plugin_localstore")
from nonebot_plugin_alconna import UniMsg
from nonebot_plugin_alconna.uniseg import get_message_id

from src.providers.platform.mentions import qq_msg_idx

from .buffer import TZ as TZ
from .buffer import Record as Record
from .buffer import display_name as display_name
from .buffer import recorder as recorder
from .buffer import render_text as render_text
from .buffer import scope_id as scope_id
from .buffer import segment_text as segment_text
from .buffer import sender_name as sender_name
from .config import history_config as history_config
from .images import ImageCache as ImageCache
from .images import MessageImage as MessageImage
from .images import image_cache as image_cache
from .sent import SentRefStore as SentRefStore
from .sent import sent_refs as sent_refs
from .window import HistoryWindow as HistoryWindow
from .window import format_image_handles as format_image_handles
from .window import format_record as format_record
from .window import format_records as format_records

# 优先级最高且不阻断，所有消息都要进缓冲——
# 包括那些触发了别的命令的消息，它们同样是上下文的一部分
_message_recorder = on_message(priority=1, block=False)


@_message_recorder.handle()
async def _(bot: Bot, event: Event, msg: UniMsg) -> None:
    try:
        record = recorder.record_event(
            event, msg, get_message_id(event, bot), ref_id=qq_msg_idx(event)
        )
        if record is not None and record.images:
            image_cache.schedule(record.images, bot=bot, event=event)
    except Exception as e:
        # 记录失败绝不能影响别的插件处理这条消息
        logger.opt(exception=e).debug("记录会话消息失败")


@get_driver().on_startup
async def _prune_image_cache() -> None:
    try:
        deleted = await run_sync(image_cache.prune)()
        if deleted:
            logger.info(f"历史图片缓存启动清理：删除 {deleted} 个过期/超限文件")
    except Exception as e:
        logger.opt(exception=e).debug("清理历史图片缓存失败")


@get_driver().on_shutdown
async def _shutdown_image_cache() -> None:
    await image_cache.shutdown()
