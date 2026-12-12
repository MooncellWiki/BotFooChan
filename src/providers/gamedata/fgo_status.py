"""FGO 国服/日服服务器状态查询与后台维护定时推送。

保留原 ``fgo_server_status`` 配置段名、定时任务 ID 与 ``fgo_server_status`` 数据目录，
原 ``/服务器状态`` 交互查询由 ``chat`` 作为工具接管，定时推送与后台管理照常工作。
"""

import base64
from collections.abc import Awaitable, Callable
from datetime import datetime
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from nonebot import get_plugin_config, logger, require
from pydantic import BaseModel, ConfigDict

require("nonebot_plugin_apscheduler")
require("nonebot_plugin_localstore")
from nonebot_plugin_apscheduler import scheduler
import nonebot_plugin_localstore as store

from src.providers.settings import register

MAINT_ACTION_CN = "maintain"
MAINT_ACTION_JP = "maint"
TZ = ZoneInfo("Asia/Shanghai")


class FgoStatusConfig(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    fgo_data_url_cn: str = (
        "https://line1-s1-bili-fate.bilibiligame.net"
        "/rongame_beta/rgfate/60_member/member.php?appVer=1.55.0"
    )
    """国服状态接口"""
    fgo_data_url_jp: str = "https://game.fate-go.jp/gamedata/top?appVer=1.0.0"
    """日服状态接口"""


fgo_status_config = register(
    "fgo_server_status",
    FgoStatusConfig,
    title="FGO 服务器状态",
    description="国服、日服维护状态的查询和推送",
    env=lambda: get_plugin_config(FgoStatusConfig),
)


def _data_dir() -> Path:
    path = store.get_data_dir(None) / "fgo_server_status"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _recv_groups_file() -> Path:
    return _data_dir() / "recv_groups.json"


def load_recv_groups() -> list[int]:
    file = _recv_groups_file()
    if not file.exists():
        return []
    try:
        groups = json.loads(file.read_text("utf-8"))
    except json.JSONDecodeError, OSError:
        return []
    return [int(group) for group in groups] if isinstance(groups, list) else []


def save_recv_groups(groups: list[int]) -> None:
    _recv_groups_file().write_text(json.dumps(groups), "utf-8")


async def fetch_gamedata_cn() -> dict[str, Any]:
    async with httpx.AsyncClient() as client:
        resp = await client.get(fgo_status_config.fgo_data_url_cn, timeout=30)
    resp.raise_for_status()

    result = resp.text.replace("%3D", "")
    if missing_padding := len(result) % 4:
        result += "=" * (4 - missing_padding)
    return json.loads(base64.b64decode(result))


async def fetch_gamedata_jp() -> dict[str, Any]:
    async with httpx.AsyncClient() as client:
        resp = await client.get(fgo_status_config.fgo_data_url_jp, timeout=30)
    resp.raise_for_status()
    return resp.json()


def _get_fail(data: dict[str, Any]) -> dict[str, Any]:
    try:
        fail = data["response"][0]["fail"]
    except KeyError, IndexError, TypeError:
        return {}
    return fail if isinstance(fail, dict) else {}


def get_action(data: dict[str, Any]) -> str | None:
    return _get_fail(data).get("action")


def get_title(data: dict[str, Any]) -> str:
    return _get_fail(data).get("title", "")


def get_detail(data: dict[str, Any]) -> str:
    return _get_fail(data).get("detail", "")


def format_server_time(data: dict[str, Any]) -> str:
    server_time = data.get("cache", {}).get("serverTime")
    dt = (
        datetime.fromtimestamp(server_time, TZ)
        if isinstance(server_time, int | float)
        else datetime.now(TZ)
    )
    return dt.strftime("%Y-%m-%d %H:%M:%S")


async def fetch_status(region: str) -> str:
    """查询国服或日服维护状态，返回人类可读文本。"""
    normalized = region.strip().lower()
    if normalized in {"cn", "b服", "国服", "zh"}:
        label = "国服"
        data = await fetch_gamedata_cn()
        maint_action = MAINT_ACTION_CN
    elif normalized in {"jp", "日服", "ja"}:
        label = "日服"
        data = await fetch_gamedata_jp()
        maint_action = MAINT_ACTION_JP
    else:
        raise ValueError("服务器类型仅支持 国服(cn) 或 日服(jp)")

    ts = format_server_time(data)
    if get_action(data) != maint_action:
        return f"FGO{label}服务器状态：正常\n获取时间：{ts}"

    lines = [f"FGO{label}服务器状态：维护中"]
    if title := get_title(data):
        lines.append(f"维护标题：{title}")
    if detail := get_detail(data):
        lines.append(f"维护公告：\n{detail}")
    lines.append(f"获取时间：{ts}")
    return "\n".join(lines)


def _load_data(file: Path) -> dict[str, Any] | None:
    if not file.exists():
        return None
    try:
        return json.loads(file.read_text("utf-8"))
    except json.JSONDecodeError, OSError:
        return None


def _save_data(file: Path, data: dict[str, Any]) -> None:
    file.write_text(json.dumps(data, ensure_ascii=False), "utf-8")


async def _push_to_groups(text: str) -> None:
    """按群号推送，由 /官q 绑定 登记的官方机器人发；发的是主动消息，占主动推送额度。"""
    from src.providers.group_binding import group_bindings, resolve_bot

    for group_id in load_recv_groups():
        if (binding := group_bindings.get(str(group_id))) is None:
            logger.warning(
                f"群号 {group_id} 还没绑定官方机器人，跳过维护推送"
                f"（在群里 @ 官方机器人发 /官q 绑定 {group_id}）"
            )
            continue
        if (bot := resolve_bot(binding)) is None:
            logger.warning(f"群号 {group_id} 对应的官方机器人不在线，跳过维护推送")
            continue
        try:
            await bot.send_to_group(binding.group_openid, message=text)
        except Exception as e:
            logger.opt(exception=e).error(f"推送维护状态到群 {group_id} 失败")


async def _check_server(
    name: str,
    fetch: Callable[[], Awaitable[dict[str, Any]]],
    data_file: Path,
    maint_action: str,
) -> None:
    try:
        data = await fetch()
    except (httpx.HTTPError, ValueError) as e:
        logger.opt(exception=e).warning(f"获取 FGO {name}游戏数据失败")
        return

    old_data = _load_data(data_file)
    _save_data(data_file, data)
    if old_data is None:
        return

    is_maint = get_action(data) == maint_action
    was_maint = get_action(old_data) == maint_action
    detail = get_detail(data)
    ts = format_server_time(data)

    if is_maint and not was_maint:
        text = f"{ts}\nFGO{name}维护开始\n维护公告：\n{detail}"
    elif was_maint and not is_maint:
        text = f"{ts}\nFGO{name}维护结束"
    elif is_maint and was_maint and detail != get_detail(old_data):
        text = f"{ts}\nFGO{name}维护公告更新\n维护公告：\n{detail}"
    else:
        return

    await _push_to_groups(text)


@scheduler.scheduled_job("cron", minute="*/5", id="fgo_server_status_cn")
async def check_cn() -> None:
    await _check_server(
        "国服", fetch_gamedata_cn, _data_dir() / "gamedata_cn.json", MAINT_ACTION_CN
    )


@scheduler.scheduled_job("cron", minute="*/5", id="fgo_server_status_jp")
async def check_jp() -> None:
    await _check_server(
        "日服", fetch_gamedata_jp, _data_dir() / "gamedata_jp.json", MAINT_ACTION_JP
    )
