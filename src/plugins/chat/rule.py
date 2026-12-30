"""判断一条消息是不是真的在叫我们。

原来直接用 ``to_me()`` 容易和群里别的机器人形成对话循环；这里借鉴 YggdrasilBot
（``triggers/index.py`` + ``triggers/bots.py``）的分层判定：

1. **防机器人循环**：本进程连着的其它账号、配置黑名单、带平台 ``bot`` 标记的账号
   （QQ 官方 / Discord / 飞书 app）以及名称含 ``[bot]`` 的账号一律不接话；
2. **直接触发（``direct``）**：私聊、明确 @ 了我们，或回复了我们发过的消息
   （依次查 ``chat_history.recorder``、持久化已发消息索引 ``sent_refs``、
   Wiki 工单交付引用 ``board.find_ticket_by_ref``、以及回复对象作者信息）；
3. **昵称唤醒词触发（``nickname``）**：开启 ``chat.wake_by_nickname`` 时，群聊正文
   命中自称 / ``NICKNAME`` / 自定义唤醒词也会唤醒，并标明触发类型交给模型判断——
   只是群友闲聊提到同名事物（例如 FGO 里的金芙芙/银芙芙）时由模型静默跳过，不乱插话。

通用对话只兜底：别的插件（显式命令、zssm、链接解析等）已经接了这条消息，就不再接话。
光靠优先级排最末不够——on_alconna、on_command 默认未必阻断，所以在别的响应器开跑前
给事件打个记号，判断时看记号就行。
"""

import re
from typing import Literal
import weakref

from nonebot import get_bots
from nonebot.adapters import Bot, Event
from nonebot.matcher import Matcher
from nonebot.message import run_preprocessor
from nonebot.rule import Rule
from nonebot.typing import T_State
from nonebot_plugin_alconna.uniseg import (
    Text,
    UniMessage,
    UniMsg,
    get_target,
)

from src.providers.agent_runtime import board, permissions
from src.providers.chat_history import recorder, scope_id, sent_refs
from src.providers.platform.mentions import (
    bot_ids,
    extract_reply_info,
    is_bot_sender,
    is_same_bot_author,
    mentions_bot,
)
from src.providers.platform.qq_forward import is_qq_forward_header

from .config import chat_config, wake_words

PASSIVE_PLUGINS = frozenset({"chat_history"})
"""只旁听、不回话的插件，它们跑过不算「已经有别的插件接了」"""

TRIGGER_KIND_KEY = "_chat_trigger_kind"
WAKE_WORD_KEY = "_chat_wake_word"

_ASCII_WORD_RE = re.compile(r"^[A-Za-z0-9_]+$")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_FORWARDED_OR_CARD_PREFIXES = ("[群聊的聊天记录]", "[卡片消息]")

_handled: dict[int, weakref.ref[Event]] = {}
"""被别的插件接走的事件；事件本身不能哈希，按 id 记、用弱引用核对是不是同一个"""


@run_preprocessor
async def _mark_handled(matcher: Matcher, event: Event) -> None:
    # 通用对话自己的响应器也会打上记号，但那时它的规则已经判断过了，不影响
    if matcher.plugin_id in PASSIVE_PLUGINS:
        return
    key = id(event)

    def forget(ref: weakref.ref[Event]) -> None:
        if _handled.get(key) is ref:
            del _handled[key]

    _handled[key] = weakref.ref(event, forget)


def handled_by_others(event: Event) -> bool:
    """这条消息是不是已经有别的插件接了"""
    ref = _handled.get(id(event))
    return ref is not None and ref() is event


def ignored_ids() -> set[str]:
    """不跟其接话的账号：本进程连着的所有号，加上配置里拉黑的"""
    return chat_config.blacklist | {
        id_ for bot in get_bots().values() for id_ in bot_ids(bot)
    }


def is_ignored(user_id: str) -> bool:
    return user_id in ignored_ids()


def is_ignored_event(bot: Bot, event: Event) -> bool:
    """发送者是否应该被忽略（自身账号、黑名单或群里其它机器人）。"""
    try:
        user_id = event.get_user_id()
    except ValueError:
        return False
    if is_ignored(user_id):
        return True
    # 超管不受昵称含 [bot] 的启发式拦截（平台明确标注 author.bot 仍拦截）
    is_super = permissions.is_superuser(user_id)
    return is_bot_sender(event, check_name_tag=not is_super)


async def _not_ignored_sender(bot: Bot, event: Event) -> bool:
    # on_alconna 注册时 type=""，before_rules 会收到 ReadyEvent 等非消息事件
    if event.get_type() != "message":
        return False
    return not is_ignored_event(bot, event)


NOT_IGNORED_SENDER = Rule(_not_ignored_sender)


async def _replied_to_self(bot: Bot, event: Event, msg: UniMessage) -> bool:
    reply_id, reply = await extract_reply_info(bot, event, msg)
    if not reply_id and reply is None:
        return False

    scope = scope_id(event)

    # 1. 最近会话缓冲里有记录最准确（能区分是不是机器人自己发的）
    if reply_id and (record := recorder.find(scope, reply_id)) is not None:
        return record.is_self

    # 2. 持久化已发消息索引：覆盖重启后、超过 200 条缓冲、以及其它插件/Worker 发的回复
    if reply_id and sent_refs.contains(bot.self_id, reply_id):
        return True

    # 3. 数据库里的 Wiki 工单交付卡片（重启后或长期工单仍可引用回复审批）
    if reply_id:
        try:
            if await board.find_ticket_by_ref(scope, reply_id) is not None:
                return True
        except Exception:
            pass

    # 4. 兜底看适配器附在回复对象上的原消息作者
    if reply is not None:
        origin = reply.origin
        for attr in ("sender", "author"):
            if (owner := getattr(origin, attr, None)) is not None:
                return is_same_bot_author(bot, owner)
    return False


def _match_single_wake_word(
    text: str, word: str, *, mode: Literal["anywhere", "prefix"]
) -> bool:
    if _ASCII_WORD_RE.fullmatch(word):
        pattern = (
            rf"^{re.escape(word)}(?![A-Za-z0-9_])"
            if mode == "prefix"
            else rf"(?<![A-Za-z0-9_]){re.escape(word)}(?![A-Za-z0-9_])"
        )
        return re.search(pattern, text, re.IGNORECASE) is not None
    lowered = text.casefold()
    needle = word.casefold()
    return lowered.startswith(needle) if mode == "prefix" else needle in lowered


def match_wake_word(msg: UniMessage) -> str | None:
    """检查消息正文是否命中唤醒词，命中则返回对应的唤醒词。"""
    if not chat_config.wake_by_nickname:
        return None
    words = wake_words()
    if not words:
        return None

    text = "".join(seg.text for seg in msg if isinstance(seg, Text)).strip()
    if (
        not text
        or text.startswith(_FORWARDED_OR_CARD_PREFIXES)
        or is_qq_forward_header(text)
    ):
        return None

    # 去掉链接，避免 URL 里带 bot 名字（如 GitHub 仓库链接）误触发
    cleaned = _URL_RE.sub(" ", text).strip()
    if not cleaned:
        return None

    mode = chat_config.wake_match_mode
    for word in words:
        if _match_single_wake_word(cleaned, word, mode=mode):
            return word
    return None


async def should_reply(bot: Bot, event: Event, msg: UniMsg, state: T_State) -> bool:
    """没有别的插件接手且发件人非机器人时：私聊 / @ / 回复我们 / 命中唤醒词均触发。"""
    if handled_by_others(event) or is_ignored_event(bot, event):
        return False

    try:
        # 规则检查时还没有「当前 bot」上下文，不传 bot 会直接抛
        if get_target(event, bot).private:
            state[TRIGGER_KIND_KEY] = "direct"
            return True
    except Exception:  # 认不出会话类型就按群聊处理，宁可不接话
        pass

    if mentions_bot(bot, event, msg) or await _replied_to_self(bot, event, msg):
        state[TRIGGER_KIND_KEY] = "direct"
        return True

    if word := match_wake_word(msg):
        state[TRIGGER_KIND_KEY] = "nickname"
        state[WAKE_WORD_KEY] = word
        return True

    return False
