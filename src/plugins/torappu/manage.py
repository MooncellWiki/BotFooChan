import httpx
from nonebot import logger
from nonebot.permission import SUPERUSER
from nonebot_plugin_alconna import Alconna, Args, Match, Option, on_alconna
from pydantic import ValidationError

from src.providers.gamedata import torappu

from .utils import NOT_BOT, call_api

USAGE = "用法：/重跑 [版本] [上一版本] [--include 路径] [--exclude 路径]"

relaunch = on_alconna(
    Alconna(
        "torappu_launch",
        Args["version?", str]["prev_version?", str],
        Option("--include", Args["include_path", str]),
        Option("--exclude", Args["exclude_path", str]),
    ),
    aliases={"重跑"},
    rule=NOT_BOT,
    permission=SUPERUSER,
    priority=10,
    block=True,
    use_cmd_start=True,
)


@relaunch.handle()
async def handle_relaunch(
    version: Match[str],
    prev_version: Match[str],
    include_path: Match[str],
    exclude_path: Match[str],
) -> None:
    if not torappu.torappu_config.torappu_auth_token:
        await relaunch.finish("未配置 TORAPPU_AUTH_TOKEN，无法发起重跑")

    versions = await call_api(relaunch, torappu.list_versions())

    if version.available:
        index = torappu.find_version(versions, version.result)
        if index is None:
            await relaunch.finish(f"未找到版本：{version.result}\n{USAGE}")
    else:
        if not versions:
            await relaunch.finish("版本列表为空，无法发起重跑")
        index = len(versions) - 1

    target = versions[index]

    if prev_version.available:
        prev_index = torappu.find_version(versions, prev_version.result)
        if prev_index is None:
            await relaunch.finish(f"未找到版本：{prev_version.result}\n{USAGE}")
        prev = versions[prev_index]
    elif index > 0:
        prev = versions[index - 1]
    else:
        await relaunch.finish(f"版本 {target.res_version} 没有上一版本，请手动指定")

    try:
        result = await torappu.launch_container(
            target.client_version,
            target.res_version,
            prev.client_version,
            prev.res_version,
            include_path.result if include_path.available else None,
            exclude_path.result if exclude_path.available else None,
        )
    except httpx.HTTPStatusError as e:
        logger.opt(colors=True, exception=e).error("发起 torappu 重跑出错")
        await relaunch.finish(
            f"发起重跑失败（HTTP {e.response.status_code}）：\n{e.response.text}"
        )
    except httpx.HTTPError as e:
        logger.opt(colors=True, exception=e).error("发起 torappu 重跑出错")
        await relaunch.finish(f"发起重跑失败，请稍后重试：\n{e!r}")
    except (ValidationError, ValueError) as e:
        logger.opt(colors=True, exception=e).error("解析 torappu 重跑返回出错")
        await relaunch.finish(
            "重跑请求已发出，但接口返回格式异常，请确认容器是否已启动"
        )

    await relaunch.finish(
        "已发起重跑：\n"
        f"{prev.client_version} / {prev.res_version}\n"
        f"→ {target.client_version} / {target.res_version}\n"
        f"容器：{result.container_name}\n"
        f"状态：{result.status}"
    )
