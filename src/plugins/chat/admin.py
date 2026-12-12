"""对话、SuperAgent Wiki 工作区与 FGO 维护推送的管理指令（仅超管）。

- ``/llm model [别名]``：查看或切换 Super 对话模型
- ``/llm worker [别名]``：查看或切换 Wiki Worker 强推理模型
- ``/wiki``：查看本群工作区、授权审批人与并发池状态
- ``/wiki 绑定 <mooncell|prts|both> [备注]``：把本群登记为 Wiki 编辑工作区
- ``/wiki 授权 [user_id] [站点] [wiki用户名]``：查看待审申请或授权本群审批人
- ``/wiki 撤销 <user_id>``：撤销本群审批人
- ``/wiki 工单``：查看本群活跃后台工单
- ``/维护推送 开启|关闭|列表 [群号]``：保留原 FGO 维护定时推送管理指令
"""

from nonebot.adapters import Bot, Event
from nonebot.adapters.qq import GroupMessageCreateEvent
from nonebot.permission import SUPERUSER
from nonebot_plugin_alconna import (
    Alconna,
    Args,
    CommandMeta,
    Match,
    Query,
    Subcommand,
    on_alconna,
)

from src.providers.agent_runtime import (
    board,
    dispatcher,
    permissions,
    runtime_config,
    stage,
)
from src.providers.chat_history import scope_id
from src.providers.gamedata.fgo_status import load_recv_groups, save_recv_groups
from src.providers.group_binding import group_bindings
from src.providers.llm import list_models
from src.providers.mediawiki import resolve_site_key
from src.providers.settings import NotPersistentError, patch

from .config import current_model

# ---------- /llm ----------

llm = on_alconna(
    Alconna(
        "llm",
        Subcommand(
            "model",
            Args["name?#Super 对话模型别名", str],
            help_text="查看可用模型，或切换 Super 对话模型",
        ),
        Subcommand(
            "worker",
            Args["name?#Wiki Worker 模型别名", str],
            help_text="查看或切换后台 Wiki Worker 强推理模型",
        ),
        meta=CommandMeta(
            description="对话与 Wiki Worker 模型的管理",
            usage="/llm model [别名] | /llm worker [别名]",
        ),
    ),
    permission=SUPERUSER,
    use_cmd_start=True,
    skip_for_unmatch=False,
    comp_config={"lite": True},
)


@llm.assign("model")
async def _(bot: Bot, event: Event, name: Query[str] = Query("model.name")):
    models = list_models()
    current = current_model()
    if not name.available:
        listing = "\n".join(
            f"- {model}（当前）" if model == current else f"- {model}"
            for model in models
        )
        await llm.finish(
            f"可用的模型：\n{listing}\n用 /llm model <别名> 切换"
            if models
            else f"模型注册表里没有模型，当前使用 {current}"
        )
    if name.result not in models:
        await llm.finish(f"没有叫 {name.result} 的模型，可选：{'、'.join(models)}")

    try:
        await patch(
            "chat",
            {"model": name.result},
            actor=f"{bot.adapter.get_name()}:{event.get_user_id()}",
        )
    except NotPersistentError as e:
        await llm.finish(f"切换失败：{e}")
    await llm.finish(f"Super 对话模型已切换为 {name.result}")


@llm.assign("worker")
async def _(bot: Bot, event: Event, name: Query[str] = Query("worker.name")):
    models = list_models()
    current = runtime_config.worker_model or f"{current_model()}（继承对话模型）"
    if not name.available:
        listing = "\n".join(
            f"- {model}（当前）"
            if model == runtime_config.worker_model
            else f"- {model}"
            for model in models
        )
        await llm.finish(
            f"当前 Worker 模型：{current}\n可用模型：\n{listing}\n"
            "用 /llm worker <别名> 切换"
            if models
            else f"当前 Worker 模型：{current}"
        )
    if name.result not in models:
        await llm.finish(f"没有叫 {name.result} 的模型，可选：{'、'.join(models)}")

    try:
        await patch(
            "agent_runtime",
            {"worker_model": name.result},
            actor=f"{bot.adapter.get_name()}:{event.get_user_id()}",
        )
    except NotPersistentError as e:
        await llm.finish(f"切换失败：{e}")
    await llm.finish(f"Wiki Worker 模型已切换为 {name.result}")


@llm.handle()
async def _():
    await llm.finish(
        "用法：\n"
        "/llm model [别名]   查看或切换 Super 对话模型\n"
        "/llm worker [别名]  查看或切换 Wiki Worker 模型"
    )


# ---------- /wiki 工作区与审批人管理 ----------

wiki_cmd = on_alconna(
    Alconna(
        "wiki",
        Subcommand(
            "绑定",
            Args["site#默认站点(mooncell|prts|both)", str]["label?#群备注名", str],
            alias={"bind"},
            help_text="把本群登记为 Wiki 编辑工作区",
        ),
        Subcommand(
            "授权",
            Args["user_id?#用户ID(member_openid)", str][
                "sites?#授权站点(all|mooncell|prts)", str
            ]["wiki_user?#Wiki用户名", str],
            alias={"approve", "auth"},
            help_text="查看待审核申请或授权群管理员审批 Wiki 写入",
        ),
        Subcommand(
            "撤销",
            Args["user_id#用户ID", str],
            alias={"revoke"},
            help_text="撤销某位用户的本群审批权限",
        ),
        Subcommand(
            "工单",
            alias={"tickets"},
            help_text="查看本群活跃后台工单",
        ),
        meta=CommandMeta(
            description="Wiki 编辑工作区与审批人管理（仅超管）",
            usage=(
                "/wiki | 绑定 <mooncell|prts|both> [备注] | "
                "授权 [uid] [站点] [wiki名] | 撤销 <uid> | 工单"
            ),
        ),
    ),
    permission=SUPERUSER,
    use_cmd_start=True,
    skip_for_unmatch=False,
    comp_config={"lite": True},
)


@wiki_cmd.assign("绑定")
async def _(
    bot: Bot,
    event: Event,
    site: Query[str] = Query("绑定.site"),
    label: Query[str] = Query("绑定.label"),
) -> None:
    scope = scope_id(event)
    raw_site = site.result.strip().lower()
    if raw_site in {"both", "all", "全部"}:
        default_site: str | None = "both"
    else:
        try:
            default_site = resolve_site_key(raw_site)
        except KeyError as e:
            await wiki_cmd.finish(str(e))
    ws = await board.upsert_workspace(
        scope,
        label=label.result.strip() if label.available else scope,
        platform=bot.adapter.get_name().lower(),
        default_site=default_site,
        wiki_enabled=True,
    )
    await wiki_cmd.finish(
        f"已将本会话（{ws.scope_id}）绑定为 Wiki 工作区「{ws.label}」，"
        f"默认站点：{ws.default_site}"
    )


@wiki_cmd.assign("授权")
async def _(
    bot: Bot,
    event: Event,
    user_id: Query[str] = Query("授权.user_id"),
    sites: Query[str] = Query("授权.sites"),
    wiki_user: Query[str] = Query("授权.wiki_user"),
) -> None:
    scope = scope_id(event)
    if not user_id.available:
        pending = await permissions.list_approvers(scope_id=scope, status="pending")
        active = await permissions.list_approvers(scope_id=scope, status="active")
        lines = ["【本群已授权审批人】"]
        lines.extend(
            f"- {a.display_name or a.user_id} ({a.user_id}) 站点:{','.join(a.sites)}"
            + (f" Wiki:{a.wiki_username}" if a.wiki_username else "")
            for a in active
        )
        if not active:
            lines.append("（暂无）")
        if pending:
            lines.append("\n【待确认的审批申请】")
            lines.extend(
                f"- {p.display_name or p.user_id} ({p.user_id}) "
                f"站点:{','.join(p.sites)} → 发送 /wiki 授权 {p.user_id}"
                for p in pending
            )
        await wiki_cmd.finish("\n".join(lines))

    raw_sites = sites.result.strip() if sites.available else "all"
    parsed_sites = (
        ["*"]
        if raw_sites.lower() in {"all", "*", "both", "全部"}
        else [
            resolve_site_key(s)
            for s in raw_sites.replace("，", ",").split(",")
            if s.strip()
        ]
    )
    row = await permissions.upsert_approver(
        scope_id=scope,
        user_id=user_id.result.strip(),
        wiki_username=wiki_user.result.strip() if wiki_user.available else "",
        sites=parsed_sites,
        status="active",
        added_by=f"{bot.adapter.get_name()}:{event.get_user_id()}",
    )
    await wiki_cmd.finish(
        f"已授权 {row.display_name or row.user_id}（{row.user_id}）审批本群写入，"
        f"站点：{','.join(row.sites)}"
    )


@wiki_cmd.assign("撤销")
async def _(event: Event, user_id: Query[str] = Query("撤销.user_id")) -> None:
    scope = scope_id(event)
    rows = await permissions.list_approvers(scope_id=scope)
    target = next((r for r in rows if r.user_id == user_id.result.strip()), None)
    if target is None:
        await wiki_cmd.finish(f"本群未找到审批人 {user_id.result}")
    await permissions.remove_approver(target.id)
    await wiki_cmd.finish(f"已撤销 {target.user_id} 在本群的 Wiki 审批权限")


@wiki_cmd.assign("工单")
async def _(event: Event) -> None:
    scope = scope_id(event)
    bundles, _ = await board.list_tickets(scope_id=scope, status="open", limit=15)
    if not bundles:
        await wiki_cmd.finish("本群目前没有进行中的后台工单")
    lines = [
        f"#{b.ticket.id} [{stage.STAGE_LABELS[b.stage]}] {b.ticket.title}"
        f"（{b.ticket.site or '未定'}）"
        for b in bundles
    ]
    await wiki_cmd.finish("本群活跃工单：\n" + "\n".join(lines))


@wiki_cmd.handle()
async def _(event: Event) -> None:
    scope = scope_id(event)
    ws = await board.get_workspace(scope)
    approvers = await permissions.list_approvers(scope_id=scope, status="active")
    pool = dispatcher.pool_status()
    ws_label = ws.label if ws else "未单独登记"
    ws_site = ws.default_site if ws else "未限定"
    lines = [
        f"当前会话：{scope}",
        f"工作区：{ws_label}（默认站点：{ws_site}）",
        f"本群授权审批人：{len(approvers)} 人",
        f"Worker 并发池：运行 {pool['active']}/{pool['max_workers']}，"
        f"排队 {pool['queued']}",
        "用法：/wiki 绑定 <mooncell|prts|both> [备注] | 授权 [uid] | 撤销 <uid> | 工单",
    ]
    await wiki_cmd.finish("\n".join(lines))


# ---------- /维护推送（保留原 fgo_server_status 管理命令） ----------

_PUSH_USAGE = "用法：/维护推送 开启|关闭|列表 [群号]"

push_manage = on_alconna(
    Alconna("fgo_push", Args["action?", str]["group_id?", int]),
    aliases={"维护推送"},
    permission=SUPERUSER,
    priority=10,
    use_cmd_start=True,
)


def _resolve_group_id(bot: Bot, event: Event, group_id: Match[int]) -> int | None:
    if group_id.available:
        return group_id.result
    if isinstance(event, GroupMessageCreateEvent) and (
        bound := group_bindings.find(bot.self_id, event.group_openid)
    ):
        return int(bound)
    return None


@push_manage.handle()
async def handle_push_manage(
    bot: Bot, event: Event, action: Match[str], group_id: Match[int]
) -> None:
    if not action.available:
        await push_manage.finish(_PUSH_USAGE)

    groups = load_recv_groups()
    match action.result:
        case "开启":
            gid = _resolve_group_id(bot, event, group_id)
            if gid is None:
                await push_manage.finish(
                    "请在已绑定群号的群内使用，或指定群号：/维护推送 开启 <群号>"
                )
            if gid in groups:
                await push_manage.finish(f"群 {gid} 已在维护推送列表中")
            groups.append(gid)
            save_recv_groups(groups)
            reply = f"已开启群 {gid} 的维护推送"
            if group_bindings.get(str(gid)) is None:
                reply += (
                    f"\n群号 {gid} 还没绑定官方机器人，"
                    f"在该群 @ 官方机器人发 /官q 绑定 {gid} 之后才会推送"
                )
            await push_manage.finish(reply)
        case "关闭":
            gid = _resolve_group_id(bot, event, group_id)
            if gid is None:
                await push_manage.finish(
                    "请在已绑定群号的群内使用，或指定群号：/维护推送 关闭 <群号>"
                )
            if gid not in groups:
                await push_manage.finish(f"群 {gid} 不在维护推送列表中")
            groups.remove(gid)
            save_recv_groups(groups)
            await push_manage.finish(f"已关闭群 {gid} 的维护推送")
        case "列表":
            if not groups:
                await push_manage.finish("维护推送列表为空")
            await push_manage.finish(
                "维护推送群列表：\n" + "\n".join(str(group) for group in groups)
            )
        case _:
            await push_manage.finish(_PUSH_USAGE)
