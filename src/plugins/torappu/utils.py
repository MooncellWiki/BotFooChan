from collections.abc import Coroutine
from typing import Any

import httpx
from nonebot import logger
from nonebot.adapters import Event
from nonebot.matcher import Matcher
from nonebot.rule import Rule
from pydantic import ValidationError

from src.providers.gamedata import torappu
from src.providers.platform.mentions import is_bot_sender


async def _not_bot(event: Event) -> bool:
    if event.get_type() != "message":
        return False
    return not is_bot_sender(event)


NOT_BOT = Rule(_not_bot)


def format_size(size: float) -> str:
    for unit in ("B", "KiB", "MiB"):
        if abs(size) < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


async def call_api[T](matcher: type[Matcher], coro: Coroutine[Any, Any, T]) -> T:
    try:
        return await coro
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            await matcher.finish("未找到相关内容")
        logger.opt(colors=True, exception=e).error("请求 torappu 接口出错")
        await matcher.finish(
            f"请求接口失败（HTTP {e.response.status_code}）：\n{e.response.text[:200]}"
        )
    except httpx.HTTPError as e:
        logger.opt(colors=True, exception=e).error("请求 torappu 接口出错")
        await matcher.finish(f"请求接口出错，请稍后重试：\n{e!r}")
    except (ValidationError, ValueError) as e:
        logger.opt(colors=True, exception=e).error("解析 torappu 接口返回出错")
        await matcher.finish("接口返回格式异常，请稍后重试或联系管理员检查 schema")


async def resolve_version(
    matcher: type[Matcher], key: str | None = None
) -> torappu.VersionSummary:
    """按版本 ID 或 res 版本号解析版本，缺省时返回最新版本"""
    versions = await call_api(matcher, torappu.list_versions())
    if not versions:
        await matcher.finish("版本列表为空")
    if key is None:
        return versions[-1]
    index = torappu.find_version(versions, key)
    if index is None:
        await matcher.finish(f"未找到版本：{key}")
    return versions[index]
