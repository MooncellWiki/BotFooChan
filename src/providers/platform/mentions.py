"""判断一条消息是不是明确 @ 了某个机器人、回复了哪条消息，以及发送者是不是别的机器人。

``to_me`` 比「被 @」宽得多：消息以 NICKNAME 开头、回复了机器人的消息都算。要的是
真被 @ 了的场合（通用对话接话、/whoami），就得自己从消息里找那个 @。
"""

from nonebot import require
from nonebot.adapters import Bot, Event

require("nonebot_plugin_alconna")
from nonebot_plugin_alconna.uniseg import At, Reply, UniMessage, reply_fetch

_ID_ATTRS = (
    "user_id",
    "id",
    "open_id",
    "union_id",
    "user_openid",
    "member_openid",
    "union_openid",
    "tiny_id",
)
_QQ_MSG_IDX = "msg_idx="
_QQ_REF_MSG_IDX = "ref_msg_idx="
_BOT_NAME_TAG = "[bot]"


def ids_of(owner: object) -> set[str]:
    """从「某个人」的模型对象里把 id 抠出来。

    各适配器的字段名不统一（QQ、Discord 是 ``id``，飞书是 ``open_id``），认不出来的
    就当没有，多收一个 id 也只是多挡一次。
    """
    return {str(value) for attr in _ID_ATTRS if (value := getattr(owner, attr, None))}


def bot_ids(bot: Bot) -> set[str]:
    """一个账号在别人眼里可能是什么 id。

    ``self_id`` 未必就是群里露出来的那个：官方 QQ 的是 AppID、发言时用的是
    ``self_info.id``，Discord 的是 application id、@ 它时用的是 ``self_info.id``，
    飞书则要看 ``bot_info.open_id``。
    """
    ids = {str(bot.self_id)}
    for attr in ("self_info", "bot_info"):
        try:
            owner = getattr(bot, attr, None)
        except Exception:  # QQ 的 self_info 在连接就绪前会抛
            continue
        ids |= ids_of(owner)
    return ids


def is_same_bot_author(bot: Bot, owner: object) -> bool:
    """判断消息/被引用消息的作者是不是当前 ``bot`` 自己。

    官方 QQ 的 ``QQReplyMessage.author`` 往往不带 ``self_info.id``，而是标了
    ``bot=True`` 且 ``username`` 与 ``bot.self_info.username`` 一致。
    """
    if ids_of(owner) & bot_ids(bot):
        return True
    if getattr(owner, "bot", False):
        owner_name = getattr(owner, "username", None)
        try:
            self_info = getattr(bot, "self_info", None)
        except Exception:
            self_info = None
        self_username = getattr(self_info, "username", None)
        if owner_name and self_username and owner_name == self_username:
            return True
    return False


def is_bot_sender(event: Event, *, check_name_tag: bool = True) -> bool:
    """判断入站消息是不是由另一个机器人发出的（避免多 bot 互相接话循环）。

    参考 YggdrasilBot ``triggers/bots.py``：
    - 平台显式标了 ``author.bot``（QQ 官方群/频道、Discord）或飞书 ``app``
    - 发送者展示名带 ``[bot]`` 标记（可通过 ``check_name_tag=False`` 对超管豁免）
    """
    author = getattr(event, "author", None)
    if getattr(author, "bot", False):
        return True

    sender = getattr(getattr(event, "event", None), "sender", None)
    if getattr(sender, "sender_type", None) == "app":
        return True

    if check_name_tag:
        for value in (
            getattr(getattr(event, "member", None), "nick", None),
            getattr(author, "global_name", None),
            getattr(author, "username", None),
        ):
            if isinstance(value, str) and _BOT_NAME_TAG in value.lower():
                return True
    return False


def _qq_scene_ext(event: Event, prefix: str) -> str:
    scene = getattr(event, "message_scene", None)
    ext = getattr(scene, "ext", None) or ()
    for value in ext:
        if isinstance(value, str) and value.startswith(prefix):
            return value.removeprefix(prefix)
    return ""


def qq_msg_idx(event: Event) -> str:
    """官方 QQ 入站消息自身的 ``msg_idx``（别人后续引用这条消息时会带回这个值）。"""
    if value := getattr(event, "msg_idx", None):
        return str(value)
    return _qq_scene_ext(event, _QQ_MSG_IDX)


def qq_ref_msg_idx(event: Event) -> str:
    """官方 QQ 回复消息时 ``message_scene.ext`` 里带的 ``ref_msg_idx``。

    ``nonebot-adapter-qq`` 仅在 ``message_type == 103`` 且 ``msg_elements`` 命中时
    才填充 ``event.reply``；缺失 ``msg_elements`` 时 ``reply_fetch`` 会返回 None，
    但 ``message_scene.ext`` 里仍然有 ``ref_msg_idx=``。
    """
    return _qq_scene_ext(event, _QQ_REF_MSG_IDX)


async def extract_reply_info(
    bot: Bot, event: Event, msg: UniMessage
) -> tuple[str, Reply | None]:
    """统一抽取一条入站消息的引用目标 ``(reply_id, reply_obj)``。

    依次检查：
    1. ``msg`` 中的 ``Reply`` 消息段
    2. 适配器 ``reply_fetch(event, bot)``（官方 QQ、飞书、Discord 都走这里）
    3. 官方 QQ ``message_scene.ext`` 中的 ``ref_msg_idx``（兜底 ``event.reply`` 缺失）
    """
    reply = next((seg for seg in msg if isinstance(seg, Reply)), None)
    if reply is None:
        try:
            reply = await reply_fetch(event, bot)
        except Exception:
            reply = None
    if reply is not None:
        return str(reply.id), reply
    if ref_idx := qq_ref_msg_idx(event):
        return ref_idx, None
    return "", None


def at_targets(bot: Bot, event: Event, msg: UniMessage) -> set[str]:
    """这条消息 @ 了谁。

    不能只看 msg：适配器判定 to_me 时，做的正是把开头/结尾那个「@机器人」从消息
    里删掉。QQ、飞书、Discord 都把原文留在 ``original_message`` 里（QQ 群 @ 事件会
    补回一个 @ 自己），飞书另外还有一份 mentions，两处都翻一遍。

    QQ 群消息的 ``original_message`` 也不全：回复别人时客户端自动带上的那个 @，
    适配器在认「回复的是谁」时就删了，之后才存原文。好在事件上还有原样的
    mentions，@ 到自己的那条带 ``is_you``（给的 id 不是 ``self_info.id``，对不上号）。
    """
    if (raw := getattr(event, "original_message", None)) is not None:
        try:
            msg = UniMessage.of(raw, bot=bot)
        except Exception:
            pass

    targets = {seg.target for seg in msg if isinstance(seg, At)}
    message = getattr(getattr(event, "event", None), "message", None)
    for mention in getattr(message, "mentions", None) or []:
        targets |= ids_of(getattr(mention, "id", None))
    # @全体成员 的 is_you 恒为真，不算
    for mention in getattr(event, "mentions", None) or []:
        if getattr(mention, "scope", None) == "single" and getattr(
            mention, "is_you", False
        ):
            targets |= bot_ids(bot)
    return targets


def mentions_bot(bot: Bot, event: Event, msg: UniMessage) -> bool:
    """消息里明确 @ 了 ``bot`` 自己"""
    return bool(at_targets(bot, event, msg) & bot_ids(bot))
