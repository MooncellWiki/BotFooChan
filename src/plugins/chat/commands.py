"""保留合并前各插件的显式命令入口（无需 @ 即可触发）。

包含原独立插件合并进 ``chat`` 后对应的直达命令：
- ``fgo_server_status``：``/服务器状态``（``/server_status``）
- ``nbnhhsh``：``/hhsh``、``/nbnhhsh``、``/好好说话``、``/人话``
- ``what2eat``：``今天吃什么``、``中午吃啥``、``晚上喝什么`` 等吃喝推荐短语
"""

import random
from typing import Any

import httpx
from nonebot import logger
from nonebot.adapters import Bot, Event
from nonebot_plugin_alconna import (
    Alconna,
    Args,
    Match,
    MultiVar,
    UniMsg,
    on_alconna,
)
from nonebot_plugin_alconna.uniseg import Image, Reply, UniMessage

from src.providers.chat_history import recorder, scope_id, segment_text
from src.providers.gamedata import fgo_status
from src.providers.platform.mentions import extract_reply_info

from . import handler, nbnhhsh
from .config import get_endpoint
from .nbnhhsh import nbnhhsh_config
from .rule import NOT_IGNORED_SENDER

_HHSH_USAGE = "/hhsh, /nbnhhsh, /好好说话, /人话 <缩写>：查询拼音首字母缩写"

_FOOD_INSPIRATIONS = (
    "路边摊或苍蝇馆子",
    "便利店随便对付一口",
    "连锁快餐，图个快",
    "自己下厨，做点简单的",
    "点外卖，不用出门",
    "汤汤水水，喝点热的",
    "干拌、不带汤的主食",
    "重辣重口",
    "清淡少油",
    "酸口开胃",
    "带点甜味的",
    "面食",
    "米饭配菜",
    "烧烤或者炸串",
    "火锅、烤肉这类围着吃的",
    "凉菜、冷吃",
    "几样小吃拼着吃",
    "异国风味，日韩、东南亚、西餐都行",
    "本地老字号",
    "最近开的新店",
    "便宜管饱",
    "稍微贵一点，犒劳自己",
    "高蛋白、健身餐路线",
    "纯素或者多吃菜",
    "早点摊风格的东西",
    "一人食，不用凑人",
    "适合多人分着吃",
    "冷门菜系，平时想不到的",
    "冰箱里的剩菜改造",
    "速食预制，五分钟搞定",
)

_DRINK_INSPIRATIONS = (
    "现磨咖啡",
    "速溶或挂耳，自己冲",
    "奶茶",
    "纯茶，绿茶乌龙红茶都行",
    "中式养生茶饮",
    "气泡水或苏打",
    "鲜榨果汁",
    "酸奶或者乳饮",
    "汤水类，当喝的也当吃的",
    "带点酒精的",
    "便利店冰柜随手拿一瓶",
    "热饮，暖手那种",
    "冰的，多加冰块",
    "无糖或者低糖",
    "甜到齁的快乐水",
    "碳酸饮料",
    "咖啡因拉满，续命用",
    "无咖啡因，晚上也能喝",
    "在家自己调，两三样材料",
    "本地特色的饮品",
    "老牌汽水，童年味道",
    "冷门口味，图个新鲜",
    "分量大，能喝很久",
    "小杯的，尝个味道",
)


# ---------- 1. FGO 服务器状态（原 fgo_server_status） ----------

server_status_cmd = on_alconna(
    Alconna("server_status", Args["region?", str]),
    aliases={"服务器状态"},
    rule=NOT_IGNORED_SENDER,
    priority=10,
    block=True,
    use_cmd_start=True,
)


@server_status_cmd.handle()
async def handle_server_status(region: Match[str]) -> None:
    if not region.available:
        await server_status_cmd.finish(
            "请输入正确的服务器类型，例如：/服务器状态 国服 或 /服务器状态 日服"
        )

    try:
        result = await fgo_status.fetch_status(region.result)
    except ValueError:
        await server_status_cmd.finish(
            "请输入正确的服务器类型，例如：/服务器状态 国服 或 /服务器状态 日服"
        )
    except httpx.HTTPError as e:
        logger.opt(colors=True, exception=e).error("请求 FGO 服务器状态出错")
        await server_status_cmd.finish(f"查询出错，请稍后重试：\n{e}")

    await server_status_cmd.finish(result)


# ---------- 2. 能不能好好说话（原 nbnhhsh） ----------

hhsh_cmd = on_alconna(
    Alconna("hhsh", Args["text?", MultiVar(str)]),
    aliases={"nbnhhsh", "好好说话", "人话"},
    rule=NOT_IGNORED_SENDER,
    priority=10,
    block=True,
    use_cmd_start=True,
)


def _format_hhsh_item(item: dict[str, Any]) -> str:
    candidates = item.get("trans") or item.get("inputting") or []
    meaning = nbnhhsh_config.nbnhhsh_split_char.join(candidates) or "暂无翻译"
    return f"原文：{item.get('name')}\n翻译：{meaning}"


async def _reply_plain_text(bot: Bot, event: Event, msg: UniMessage) -> str:
    reply_id, reply = await extract_reply_info(bot, event, msg)
    if reply is not None and reply.msg:
        raw = reply.msg
        if isinstance(raw, str):
            raw = event.get_message().__class__(raw)
        reply_msg = UniMessage.of(raw, bot=bot)
        return "".join(
            segment_text(seg) for seg in reply_msg if not isinstance(seg, Image | Reply)
        ).strip()
    if reply_id and (record := recorder.find(scope_id(event), reply_id)) is not None:
        return record.text.strip()
    return ""


@hhsh_cmd.handle()
async def handle_hhsh(
    bot: Bot, event: Event, msg: UniMsg, text: Match[tuple[str, ...]]
) -> None:
    query = " ".join(text.result).strip() if text.available else ""
    if not query:
        query = await _reply_plain_text(bot, event, msg)
    if not query:
        await hhsh_cmd.finish(_HHSH_USAGE)

    try:
        rows = await nbnhhsh.guess_raw(query)
    except httpx.HTTPError as e:
        logger.opt(colors=True, exception=e).error(
            "failed to fetch guess from nbnhhsh api"
        )
        await hhsh_cmd.finish(f"查询出错，请稍后重试：\n{e!r}")

    if not rows:
        await hhsh_cmd.finish("未找到相关结果")

    await hhsh_cmd.finish("\n".join(_format_hhsh_item(r) for r in rows))


# ---------- 3. 今天吃什么 / 喝什么（原 what2eat） ----------

eat_cmd = on_alconna(
    Alconna(
        "re:(今天|下午|[早中午晚][上饭餐午]|夜宵|今晚)吃(什么|啥|点啥)(帮助)?[?？]?"
    ),
    rule=NOT_IGNORED_SENDER,
    priority=10,
    block=True,
    use_cmd_start=True,
)
drink_cmd = on_alconna(
    Alconna(
        "re:(今天|下午|[早中午晚][上饭餐午]|夜宵|今晚)喝(什么|啥|点啥)(帮助)?[?？]?"
    ),
    rule=NOT_IGNORED_SENDER,
    priority=10,
    block=True,
    use_cmd_start=True,
)


def _recommend_hint(verb: str, pool: tuple[str, ...]) -> str:
    picks = "；".join(random.sample(pool, min(3, len(pool))))
    return (
        f"【吃喝推荐提示】用户正在问这一餐{verb}什么。结合当前餐段和对方的记忆画像"
        f"（地区、口味、忌口），给出 1~4 样具体到菜品/饮品或店类的建议，拉开差距；"
        f"可参考灵感方向（与餐段或忌口冲突可忽略）：{picks}。"
        "用口语化一两句话说完，不要用 Markdown 列表。"
    )


@eat_cmd.handle()
async def handle_eat(bot: Bot, event: Event, msg: UniMsg) -> None:
    if get_endpoint() is None:
        await eat_cmd.finish("推荐功能还没有配置 LLM，请联系机器人管理员")
    await handler.handle(
        bot,
        event,
        msg,
        trigger_kind="direct",
        extra_hint=_recommend_hint("吃", _FOOD_INSPIRATIONS),
    )


@drink_cmd.handle()
async def handle_drink(bot: Bot, event: Event, msg: UniMsg) -> None:
    if get_endpoint() is None:
        await drink_cmd.finish("推荐功能还没有配置 LLM，请联系机器人管理员")
    await handler.handle(
        bot,
        event,
        msg,
        trigger_kind="direct",
        extra_hint=_recommend_hint("喝", _DRINK_INSPIRATIONS),
    )
