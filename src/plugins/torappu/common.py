import json
from typing import Any

from nonebot_plugin_alconna import Alconna, Args, Match, on_alconna

from src.providers.gamedata import torappu

from .utils import NOT_BOT, call_api, format_size, resolve_version

MAX_RESULTS = 10

status_cmd = on_alconna(
    Alconna("torappu_status"),
    aliases={"torappu状态"},
    rule=NOT_BOT,
    priority=10,
    block=True,
    use_cmd_start=True,
)

version_cmd = on_alconna(
    Alconna("torappu_version", Args["version?", str]),
    aliases={"torappu版本"},
    rule=NOT_BOT,
    priority=10,
    block=True,
    use_cmd_start=True,
)

search_cmd = on_alconna(
    Alconna("torappu_search", Args["keyword?", str]["version?", str]),
    aliases={"torappu搜索"},
    rule=NOT_BOT,
    priority=10,
    block=True,
    use_cmd_start=True,
)

detail_cmd = on_alconna(
    Alconna("torappu_detail", Args["asset?", str]["version?", str]),
    aliases={"torappu详情"},
    rule=NOT_BOT,
    priority=10,
    block=True,
    use_cmd_start=True,
)

dir_cmd = on_alconna(
    Alconna("torappu_dir", Args["directory?", str]["version?", str]),
    aliases={"torappu目录"},
    rule=NOT_BOT,
    priority=10,
    block=True,
    use_cmd_start=True,
)

files_cmd = on_alconna(
    Alconna("torappu_files", Args["keyword?", str]),
    aliases={"torappu文件"},
    rule=NOT_BOT,
    priority=10,
    block=True,
    use_cmd_start=True,
)

bundle_cmd = on_alconna(
    Alconna("torappu_bundle", Args["query?", str]["version?", str]),
    aliases={"torappu包"},
    rule=NOT_BOT,
    priority=10,
    block=True,
    use_cmd_start=True,
)

item_cmd = on_alconna(
    Alconna("torappu_item", Args["item?", str]),
    aliases={"材料需求"},
    rule=NOT_BOT,
    priority=10,
    block=True,
    use_cmd_start=True,
)


@status_cmd.handle()
async def handle_status() -> None:
    health = await call_api(status_cmd, torappu.get_health())
    versions = await call_api(status_cmd, torappu.list_versions())

    lines = [
        f"torappu 服务状态：{'正常' if health.ok else '异常'}",
        f"版本总数：{len(versions)}",
    ]
    if versions:
        latest = versions[-1]
        lines.append(f"最新版本：{latest.client_version} / {latest.res_version}")
        lines.append(
            f"资源就绪：{'是' if latest.is_ready else '否'}"
            f"（资源映射：{latest.asset_mapping_status}）"
        )
    await status_cmd.finish("\n".join(lines))


@version_cmd.handle()
async def handle_version(version: Match[str]) -> None:
    versions = await call_api(version_cmd, torappu.list_versions())
    if not versions:
        await version_cmd.finish("版本列表为空")

    if not version.available:
        lines = [f"最近 {min(len(versions), MAX_RESULTS)} 个版本："]
        for v in reversed(versions[-MAX_RESULTS:]):
            ready = "✅" if v.is_ready else "⏳"
            lines.append(
                f"{ready} #{v.id} {v.client_version} / {v.res_version}"
                f"（映射：{v.asset_mapping_status}）"
            )
        await version_cmd.finish("\n".join(lines))

    index = torappu.find_version(versions, version.result)
    if index is None:
        await version_cmd.finish(f"未找到版本：{version.result}")

    summary = versions[index]
    detail = await call_api(version_cmd, torappu.get_version_detail(summary.id))

    lines = [
        f"版本 #{detail.id}",
        f"客户端版本：{detail.client_version}",
        f"资源版本：{detail.res_version}",
        f"资源就绪：{'是' if detail.is_ready else '否'}"
        f"（资源映射：{summary.asset_mapping_status}）",
    ]
    try:
        hot_update = json.loads(detail.hot_update_list)
    except json.JSONDecodeError, TypeError:
        hot_update = {}
    if ab_infos := hot_update.get("abInfos"):
        total_size = sum(info.get("totalSize", 0) for info in ab_infos)
        lines.append(f"资源包数量：{len(ab_infos)}")
        lines.append(f"资源总大小：{format_size(total_size)}")
    await version_cmd.finish("\n".join(lines))


@search_cmd.handle()
async def handle_search(keyword: Match[str], version: Match[str]) -> None:
    if not keyword.available:
        await search_cmd.finish("用法：/torappu搜索 <关键词> [版本]")

    ver = await resolve_version(
        search_cmd, version.result if version.available else None
    )
    results = await call_api(
        search_cmd, torappu.search_manifest(ver.id, keyword.result)
    )
    if not results:
        await search_cmd.finish(f"版本 {ver.res_version} 中未找到：{keyword.result}")

    lines = [f"版本 {ver.res_version} 搜索结果（共 {len(results)} 条）："]
    for node in results[:MAX_RESULTS]:
        suffix = "/" if node.node_type != "file" else ""
        lines.append(f"{node.path}{suffix}")
    if len(results) > MAX_RESULTS:
        lines.append(f"……仅显示前 {MAX_RESULTS} 条")
    await search_cmd.finish("\n".join(lines))


@detail_cmd.handle()
async def handle_detail(asset: Match[str], version: Match[str]) -> None:
    if not asset.available:
        await detail_cmd.finish(
            "用法：/torappu详情 <资源完整路径> [版本]\n资源路径可通过 /torappu搜索 获取"
        )

    ver = await resolve_version(
        detail_cmd, version.result if version.available else None
    )
    detail = await call_api(
        detail_cmd, torappu.get_manifest_detail(ver.id, asset.result)
    )

    lines = [f"资源：{detail.asset_name}", f"版本：{ver.res_version}"]
    if detail.short_name:
        lines.append(f"短名称：{detail.short_name}")
    if detail.asset_path:
        lines.append(f"资源路径：{detail.asset_path}")
    lines.append(f"所属 bundle：{detail.bundle_path}")
    if detail.bundle_size is not None:
        lines.append(f"bundle 大小：{format_size(detail.bundle_size)}")
    if detail.bundle_hash:
        lines.append(f"bundle 哈希：{detail.bundle_hash}")
    await detail_cmd.finish("\n".join(lines))


@dir_cmd.handle()
async def handle_dir(directory: Match[str], version: Match[str]) -> None:
    ver = await resolve_version(dir_cmd, version.result if version.available else None)
    target = directory.result if directory.available else None
    children = await call_api(dir_cmd, torappu.list_manifest_children(ver.id, target))
    if not children:
        await dir_cmd.finish(f"目录 {target or '/'} 为空")

    lines = [f"版本 {ver.res_version} 目录 {target or '/'}（共 {len(children)} 项）："]
    for node in children[:MAX_RESULTS]:
        suffix = "/" if node.node_type != "file" else ""
        lines.append(f"{node.name}{suffix}")
    if len(children) > MAX_RESULTS:
        lines.append(f"……仅显示前 {MAX_RESULTS} 项")
    await dir_cmd.finish("\n".join(lines))


@files_cmd.handle()
async def handle_files(keyword: Match[str]) -> None:
    if not keyword.available:
        await files_cmd.finish(
            "用法：/torappu文件 <关键词>（搜索）或 /torappu文件 <目录路径>/（列目录）"
        )

    if keyword.result.endswith("/"):
        listing = await call_api(
            files_cmd, torappu.list_files(keyword.result.strip("/"))
        )
        children = listing.children
        lines = [f"目录 {listing.dir.path or '/'}（共 {len(children)} 项）："]
        for child in children[:MAX_RESULTS]:
            if child.is_dir:
                lines.append(f"{child.name}/")
            else:
                lines.append(f"{child.name}（{format_size(child.size)}）")
        if len(children) > MAX_RESULTS:
            lines.append(f"……仅显示前 {MAX_RESULTS} 项")
        await files_cmd.finish("\n".join(lines))

    search = await call_api(files_cmd, torappu.search_files(keyword.result))
    results = search.results
    if not results:
        await files_cmd.finish(f"未找到文件：{keyword.result}")

    suffix_note = "+" if search.truncated else ""
    lines = [f"文件搜索结果（共 {len(results)}{suffix_note} 条）："]
    for file in results[:MAX_RESULTS]:
        suffix = "/" if file.is_dir else f"（{format_size(file.size)}）"
        lines.append(f"{file.path}{suffix}")
    if len(results) > MAX_RESULTS or search.truncated:
        more_hint = "，结果已截断请缩小关键词" if search.truncated else ""
        lines.append(f"……仅显示前 {MAX_RESULTS} 条{more_hint}")
    await files_cmd.finish("\n".join(lines))


def _format_bundle(bundle: torappu.BundleDetails, *, include_path: bool = False) -> str:
    prefix = f"#{bundle.id} {bundle.path}\n" if include_path else ""
    return (
        f"{prefix}"
        f"版本 #{bundle.version_id} {bundle.version_res}\n"
        f"大小：{format_size(bundle.file_size)}\n"
        f"哈希:{bundle.file_hash[:16]}…"
    )


@bundle_cmd.handle()
async def handle_bundle(query: Match[str], version: Match[str]) -> None:
    if not query.available:
        await bundle_cmd.finish("用法：/torappu包 <bundle路径|ID> [版本]")

    if query.result.isdigit():
        bundle = await call_api(bundle_cmd, torappu.get_bundle(int(query.result)))
        await bundle_cmd.finish(f"bundle：{bundle.path}\n{_format_bundle(bundle)}")

    version_id = None
    if version.available:
        ver = await resolve_version(bundle_cmd, version.result)
        version_id = ver.id
    page = await call_api(
        bundle_cmd, torappu.filter_bundles(path=query.result, version_id=version_id)
    )
    bundles = sorted(page.bundles, key=lambda b: b.version_id, reverse=True)
    if not bundles:
        await bundle_cmd.finish(f"未找到 bundle：{query.result}")

    more = "+" if page.next_cursor else ""
    lines = [f"bundle：{query.result}（共 {len(bundles)}{more} 条记录）"]
    lines.extend(_format_bundle(bundle, include_path=True) for bundle in bundles[:5])
    if len(bundles) > 5 or page.next_cursor:
        lines.append("……仅显示最近 5 条")
    await bundle_cmd.finish("\n".join(lines))


@item_cmd.handle()
async def handle_item(item: Match[str]) -> None:
    if not item.available:
        await item_cmd.finish("用法：/材料需求 <道具名>")

    demand = await call_api(item_cmd, torappu.get_item_demand(item.result))
    if not demand:
        await item_cmd.finish(f"暂无 {item.result} 的需求数据")

    def char_total(info: dict[str, Any]) -> int:
        return (
            info.get("elite", 0)
            + info.get("skill", 0)
            + sum(info.get("mastery", []))
            + info.get("uniequip", 0)
        )

    lines = [
        f"{item.result} 需求统计（共 {len(demand)} 名干员）：",
        f"精英化：{sum(info.get('elite', 0) for info in demand.values())}",
        f"技能升级：{sum(info.get('skill', 0) for info in demand.values())}",
        f"技能专精：{sum(sum(info.get('mastery', [])) for info in demand.values())}",
        f"模组：{sum(info.get('uniequip', 0) for info in demand.values())}",
        "需求最高：",
    ]
    top_chars = sorted(demand.values(), key=char_total, reverse=True)[:5]
    lines.extend(
        f"{info.get('name', '未知')}（{info.get('rarity', '?')}★）：{char_total(info)}"
        for info in top_chars
    )
    await item_cmd.finish("\n".join(lines))
