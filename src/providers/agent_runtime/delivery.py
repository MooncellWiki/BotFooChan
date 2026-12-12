"""多渠道出站投递与 QQ 官方机器人被动回复窗口管理。

QQ 官方机器人硬约束（借鉴 Super-110 adaptor-qqbot）：
- 被动回复同一条触发 ``msg_id`` 有效期 5 分钟，最多回 5 条（递增 ``msg_seq``）；
- 主动推送额度极少，不能拿来发普通任务完工通知。

因此这里按 ``scope_id`` 记录最近一条入站触发消息的 ``msg_id``、时间与已用 ``seq``：
- 窗口内：复用原 ``msg_id`` + 递增 ``msg_seq`` 被动发出（0 主动额度）；
- 超窗：仅在工作区显式开启 ``allow_proactive_notify`` 时走主动推送，否则标记为
  ``deferred``，留待 WebUI 展示或群内下次有人 @ 时顺带交付。
"""

from dataclasses import dataclass
import time
from typing import Any

import nonebot
from nonebot import logger
from nonebot.adapters import Bot, Event
from nonebot.adapters.qq import Bot as QQBot
from nonebot.adapters.qq import (
    C2CMessageCreateEvent,
    GroupMessageCreateEvent,
)
from nonebot.adapters.qq import (
    Message as QQMessage,
)
from nonebot.adapters.qq import (
    MessageSegment as QQMS,
)
from nonebot_plugin_alconna.uniseg import Target, UniMessage, get_message_id, get_target

PASSIVE_WINDOW_SEC = 290.0
"""QQ 官方被动回复窗口留 10 秒安全余量（官方上限 300 秒）"""
MAX_PASSIVE_REPLIES = 5
"""单条触发 msg_id 最多被动回复条数"""


@dataclass
class InboundWindow:
    msg_id: str
    received_at: float
    used_seq: int
    bot_id: str
    adapter: str
    target_json: dict[str, Any]

    @property
    def passive_available(self) -> bool:
        return (
            bool(self.msg_id)
            and (time.monotonic() - self.received_at) < PASSIVE_WINDOW_SEC
            and self.used_seq < MAX_PASSIVE_REPLIES
        )

    def next_seq(self) -> int:
        self.used_seq += 1
        return self.used_seq


@dataclass(frozen=True)
class DeliveryReceipt:
    delivered: bool
    ref_id: str = ""
    used_proactive: bool = False
    deferred_reason: str = ""


_windows: dict[str, InboundWindow] = {}


def extract_target_info(bot: Bot, event: Event) -> dict[str, Any]:
    """把当前事件抽取为可落库的序列化目标字典。"""
    adapter = bot.adapter.get_name()
    if isinstance(event, GroupMessageCreateEvent):
        return {
            "platform": "qq",
            "kind": "group",
            "id": event.group_openid,
            "bot_id": bot.self_id,
        }
    if isinstance(event, C2CMessageCreateEvent):
        return {
            "platform": "qq",
            "kind": "private",
            "id": event.author.user_openid,
            "bot_id": bot.self_id,
        }
    try:
        target = get_target(event, bot)
        return {
            "platform": adapter,
            "kind": "private" if target.private else "group",
            "id": target.id,
            "parent_id": target.parent_id,
            "channel": target.channel,
            "private": target.private,
            "scope": target.scope,
            "bot_id": bot.self_id,
        }
    except Exception:
        return {
            "platform": adapter,
            "kind": "unknown",
            "id": event.get_user_id(),
            "bot_id": bot.self_id,
        }


def record_inbound(
    scope_id: str,
    bot: Bot,
    event: Event,
    *,
    initial_used_seq: int = 0,
) -> InboundWindow:
    """收到入站消息时刷新该会话的被动回复窗口。"""
    msg_id = ""
    if isinstance(event, GroupMessageCreateEvent | C2CMessageCreateEvent):
        msg_id = event.id
    else:
        try:
            msg_id = get_message_id(event, bot)
        except Exception:
            msg_id = ""

    win = InboundWindow(
        msg_id=msg_id,
        received_at=time.monotonic(),
        used_seq=initial_used_seq,
        bot_id=bot.self_id,
        adapter=bot.adapter.get_name(),
        target_json=extract_target_info(bot, event),
    )
    _windows[scope_id] = win
    return win


def mark_passive_reply_used(scope_id: str, count: int = 1) -> None:
    """Super 直接用 event 回复后，同步递增已用 seq，避免与后台投递撞号。"""
    if (win := _windows.get(scope_id)) is not None:
        win.used_seq += count


def get_window(scope_id: str) -> InboundWindow | None:
    return _windows.get(scope_id)


def _extract_qq_ref_id(result: Any) -> str:
    ext = getattr(result, "ext_info", None)
    if ref_idx := getattr(ext, "ref_idx", None):
        return str(ref_idx)
    if msg_id := getattr(result, "id", None):
        return str(msg_id)
    return ""


async def _send_qq(
    scope_id: str,
    bot: QQBot,
    target: dict[str, Any],
    *,
    text: str | None,
    image_bytes: bytes | None,
    allow_proactive: bool,
) -> DeliveryReceipt:
    kind = target.get("kind")
    openid = str(target.get("id", ""))
    if not openid or kind not in {"group", "private"}:
        return DeliveryReceipt(False, deferred_reason="invalid_qq_target")

    win = _windows.get(scope_id)
    use_passive = (
        win is not None and win.passive_available and win.bot_id == bot.self_id
    )
    if not use_passive and not allow_proactive:
        return DeliveryReceipt(False, deferred_reason="qq_passive_window_expired")

    msg = QQMessage()
    if image_bytes:
        msg += QQMS.file_image(image_bytes)
    if text:
        msg += QQMS.text(text)
    if not msg:
        return DeliveryReceipt(False, deferred_reason="empty_message")

    send_fn = bot.send_to_group if kind == "group" else bot.send_to_c2c
    try:
        if use_passive and win is not None:
            seq = win.next_seq()
            result = await send_fn(openid, message=msg, msg_id=win.msg_id, msg_seq=seq)
            return DeliveryReceipt(True, ref_id=_extract_qq_ref_id(result))
        result = await send_fn(openid, message=msg)
        logger.info(f"QQ 主动推送交付到 {kind}:{openid}（被动窗口已过）")
        return DeliveryReceipt(
            True, ref_id=_extract_qq_ref_id(result), used_proactive=True
        )
    except Exception as e:
        logger.opt(exception=e).warning(f"QQ 投递失败（scope={scope_id}）")
        return DeliveryReceipt(False, deferred_reason=f"qq_send_error:{e!r}")


async def deliver_to_scope(
    scope_id: str,
    *,
    bot_id: str,
    target_json: dict[str, Any],
    text: str | None = None,
    image_bytes: bytes | None = None,
    allow_proactive: bool = False,
) -> DeliveryReceipt:
    """把后台 Worker 产出投递回原聊天会话。"""
    bots = nonebot.get_bots()
    bot = bots.get(bot_id)
    if bot is None and bots:
        platform = str(target_json.get("platform", ""))
        bot = next(
            (
                b
                for b in bots.values()
                if platform.lower() in b.adapter.get_name().lower()
            ),
            None,
        )
    if bot is None:
        return DeliveryReceipt(False, deferred_reason="bot_offline")

    if isinstance(bot, QQBot):
        return await _send_qq(
            scope_id,
            bot,
            target_json,
            text=text,
            image_bytes=image_bytes,
            allow_proactive=allow_proactive,
        )

    # 飞书 / Discord 等支持主动发信的平台直接走 uniseg Target
    uni = UniMessage()
    if image_bytes:
        uni = uni.image(raw=image_bytes)
    if text:
        uni = uni.text(text)
    if not uni:
        return DeliveryReceipt(False, deferred_reason="empty_message")

    try:
        target = Target(
            id=str(target_json.get("id", "")),
            parent_id=str(target_json.get("parent_id", "")),
            channel=bool(target_json.get("channel", False)),
            private=bool(target_json.get("private", False)),
            scope=target_json.get("scope"),
            self_id=bot.self_id,
        )
        receipt = await uni.send(target=target, bot=bot)
    except Exception as e:
        logger.opt(exception=e).warning(f"跨平台投递失败（scope={scope_id}）")
        return DeliveryReceipt(False, deferred_reason=f"send_error:{e!r}")

    ref_id = ""
    for raw in getattr(receipt, "msg_ids", None) or []:
        if isinstance(raw, dict):
            if isinstance(data := raw.get("data"), dict):
                raw = data
            for key in ("message_id", "id", "msg_id"):
                if raw.get(key) is not None:
                    ref_id = str(raw[key])
                    break
        elif raw is not None:
            ref_id = str(getattr(raw, "id", None) or raw)
        if ref_id:
            break
    return DeliveryReceipt(True, ref_id=ref_id)
