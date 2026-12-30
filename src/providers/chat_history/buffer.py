"""群聊消息环形缓冲。

只放内存、不落库：需要的本来就只有最近一两百条，重启后重新积累即可，
也免得把整个群的聊天记录长期存下来。消息里的图片只保留轻量索引，
实际字节由 :mod:`.images` 后台异步压成模型尺寸后落盘缓存，供模型按需查看。
"""

from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime
import re
from zoneinfo import ZoneInfo

from nonebot.adapters import Event
from nonebot.adapters.discord import GuildMessageCreateEvent
from nonebot_plugin_alconna.uniseg import (
    At,
    AtAll,
    Emoji,
    Image,
    Reply,
    Segment,
    Text,
    UniMessage,
)

from src.providers.platform.qq_card import extract_qq_card
from src.providers.platform.qq_forward import (
    MAX_FORWARD_IMAGES,
    extract_qq_forward,
)

from .config import history_config
from .images import MessageImage

TZ = ZoneInfo("Asia/Shanghai")

# 官方 QQ 部分图片消息会在文本段里附带原始附件占位标签，记入历史时去掉免得占篇幅
_QQ_ATTACHMENT_TAG = re.compile(
    r'<attachmentType="[^"]*",attachmentIndex=\d+(?:,description="[^"]*")?>'
)


@dataclass(frozen=True)
class Record:
    """一条被记下来的消息"""

    user_id: str
    name: str
    text: str
    at: datetime
    message_id: str
    is_self: bool = False
    """是不是机器人自己说的"""
    seq: int = 0
    """会话内的递增编号，进缓冲时分配；模型翻记录、看图时用它指认消息"""
    ref_id: str = ""
    """平台引用索引（如官方 QQ 的 msg_idx / ref_idx），被回复时事件给的是这个"""
    images: tuple[MessageImage, ...] = ()
    """消息里附带的图片元数据（按出现顺序编号，用于按需看图与补捞引用图）"""
    detail: str = ""
    """完整展开文本（如链接卡片的原文与译文）；群聊列表仅显 ``text``，被引用时展开"""

    def matches_id(self, message_id: str) -> bool:
        return bool(message_id) and (
            self.message_id == message_id or self.ref_id == message_id
        )


def scope_id(event: Event) -> str:
    """消息归属的会话（群/频道/私聊）"""
    # Discord 的 session id 就是用户 id，不带频道，只能自己取；私聊仍按人算
    if isinstance(event, GuildMessageCreateEvent):
        return str(event.channel_id)
    user_id = event.get_user_id()
    try:
        session_id = event.get_session_id()
    except ValueError:
        return user_id
    # 各适配器的群/频道会话 id 都以 _{user_id} 结尾，去掉后就是会话本身
    return session_id.removesuffix(f"_{user_id}") or user_id


def display_name(source: object) -> str | None:
    """事件或被回复消息（``Reply.origin``）里发送者的展示名，取不到时为 None。

    没有统一接口：先看群里的昵称 ``member.nick``（Discord、QQ 频道），再看
    Discord 的显示名 ``author.global_name``，最后是 ``author.username``（QQ 官方、
    Discord 的账号名）。飞书的事件里不带昵称。Discord 没给的字段是 UNSET 而不是
    None，所以只认字符串。
    """
    author = getattr(source, "author", None)
    for value in (
        getattr(getattr(source, "member", None), "nick", None),
        getattr(author, "global_name", None),
        getattr(author, "username", None),
    ):
        if isinstance(value, str) and value:
            return value
    return None


def sender_name(event: Event) -> str:
    """发送者的展示名，取不到时退回用户 id"""
    return display_name(event) or event.get_user_id()


def segment_text(seg: Segment) -> str:
    """单个消息段的文本形式，非文本段落用占位符表示"""
    if isinstance(seg, Text):
        return _QQ_ATTACHMENT_TAG.sub("", seg.text)
    if isinstance(seg, At):
        return f"@{seg.display or seg.target}"
    if isinstance(seg, AtAll):
        return "@全体成员"
    if isinstance(seg, Emoji):
        return seg.name or "[表情]"
    if isinstance(seg, Image):
        return "[图片]"
    return f"[{seg.__class__.__name__.lower()}]"


def render_text(msg: UniMessage) -> str:
    """把消息渲染成一行纯文本，非文本段落用占位符表示"""
    if (card := extract_qq_card(msg)) is not None:
        extras = [segment_text(seg) for seg in msg if not isinstance(seg, Text)]
        card_text = card.format_text(
            preview_placeholder="[封面图]" if card.preview_url else ""
        )
        return " ".join([*extras, *card_text.split()])
    if (forward := extract_qq_forward(msg)) is not None:
        direct_images = list(msg.get(Image))
        extras = [
            segment_text(seg)
            for seg in msg
            if not isinstance(seg, Text | Emoji | At | AtAll | Reply)
        ]
        forward_text = forward.format_text(
            compact=True,
            max_images=MAX_FORWARD_IMAGES,
            start_index=len(direct_images) + 1,
        )
        return " ".join([*extras, *forward_text.split()])
    return " ".join("".join(segment_text(seg) for seg in msg).split())


class Recorder:
    """按会话保留最近若干条消息"""

    def __init__(self, size: int) -> None:
        self.size = size
        self._buffers: dict[str, deque[Record]] = {}
        self._next_seqs: dict[str, int] = {}

    def _buffer(self, scope: str) -> deque[Record]:
        return self._buffers.setdefault(scope, deque(maxlen=self.size))

    def next_seq(self, scope: str) -> int:
        """下一条进缓冲的消息将拿到的编号"""
        return self._next_seqs.get(scope, 1)

    def push(self, scope: str, record: Record) -> Record | None:
        if not record.text and not record.images:
            return None
        seq = self.next_seq(scope)
        self._next_seqs[scope] = seq + 1
        stored = replace(record, seq=seq)
        self._buffer(scope).append(stored)
        return stored

    def record_event(
        self, event: Event, msg: UniMessage, message_id: str, ref_id: str = ""
    ) -> Record | None:
        image_segs = list(msg.get(Image))
        if (card := extract_qq_card(msg)) is not None and card.preview_url:
            image_segs.append(Image(url=card.preview_url))
        elif (forward := extract_qq_forward(msg)) is not None and forward.images:
            image_segs.extend(
                Image(url=att.url) for att in forward.images[:MAX_FORWARD_IMAGES]
            )
        images = tuple(
            MessageImage(index=index, segment=seg)
            for index, seg in enumerate(image_segs, 1)
        )
        return self.push(
            scope_id(event),
            Record(
                user_id=event.get_user_id(),
                name=sender_name(event),
                text=render_text(msg),
                at=datetime.now(TZ),
                message_id=message_id,
                ref_id=ref_id,
                images=images,
            ),
        )

    def record_self(
        self,
        scope: str,
        name: str,
        text: str,
        self_id: str,
        message_id: str = "",
        ref_id: str = "",
        detail: str = "",
    ) -> Record | None:
        """记下机器人自己的发言，下一轮对话才接得上自己说过的话"""
        return self.push(
            scope,
            Record(
                user_id=self_id,
                name=name,
                text=" ".join(text.split()),
                at=datetime.now(TZ),
                message_id=message_id,
                is_self=True,
                ref_id=ref_id,
                detail=detail,
            ),
        )

    def records(self, scope: str) -> list[Record]:
        """缓冲里的全部消息，旧的在前"""
        return list(self._buffers.get(scope, ()))

    def recent(self, scope: str, limit: int) -> list[Record]:
        """最近的消息，旧的在前"""
        return self.records(scope)[-limit:]

    def find(self, scope: str, message_id: str) -> Record | None:
        """按消息 id 找回被回复的那条"""
        if not message_id:
            return None
        # Discord 的 Reply.id 是 Snowflake（int 子类），和记下来的 str 对不上
        message_id = str(message_id)
        buffer = self._buffers.get(scope)
        if not buffer:
            return None
        return next((r for r in buffer if r.matches_id(message_id)), None)


recorder = Recorder(history_config.size)
"""全局缓冲：记录钩子写入，各插件拼上下文时读取"""
