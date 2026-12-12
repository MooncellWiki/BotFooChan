"""PRTS / 明日方舟 Torappu 解包资源站数据源与配置。

保留原 ``torappu`` 配置段名，复用已有 ``TORAPPU_API_URL`` / ``TORAPPU_AUTH_TOKEN``
以及数据库中的配置与 WebUI 运维页。
"""

from typing import Any
from urllib.parse import quote

import httpx
from nonebot import get_plugin_config
from pydantic import BaseModel, ConfigDict, Field

from src.providers.settings import register


class TorappuConfig(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    torappu_api_url: str = "https://torappu.prts.wiki"
    """torappu 接口地址"""
    torappu_auth_token: str | None = Field(
        default=None, json_schema_extra={"secret": True}
    )
    """发起重跑用的 token，不配时重跑不可用"""


torappu_config = register(
    "torappu",
    TorappuConfig,
    title="Torappu",
    description="明日方舟解包数据查询与重跑",
    env=lambda: get_plugin_config(TorappuConfig),
)


def _api_url(path: str) -> httpx.URL:
    return httpx.URL(torappu_config.torappu_api_url).join(path)


async def _get_json(path: str, params: dict[str, Any] | None = None) -> Any:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(_api_url(path), params=params)
    resp.raise_for_status()
    return resp.json()


def find_version(versions: list[dict[str, Any]], key: str) -> int | None:
    """按版本 ID 或 res 版本号查找，返回列表下标。"""
    for index, version in enumerate(versions):
        if key in (str(version["id"]), version["resVersion"]):
            return index
    return None


async def resolve_version(key: str | None = None) -> dict[str, Any]:
    """按版本 ID 或 res 版本号解析版本，缺省时返回最新版本。"""
    versions = await list_versions()
    if not versions:
        raise ValueError("Torappu 版本列表为空")
    if key is None or not key.strip():
        return versions[-1]
    idx = find_version(versions, key.strip())
    if idx is None:
        raise ValueError(f"未找到 Torappu 版本：{key}")
    return versions[idx]


async def get_health() -> dict[str, Any]:
    return await _get_json("/api/v1/_health")


async def list_versions() -> list[dict[str, Any]]:
    return await _get_json("/api/v1/version")


async def get_version_detail(version_id: int) -> dict[str, Any]:
    return await _get_json(f"/api/v1/version/{version_id}")


async def search_manifest(version_id: int, keyword: str) -> list[dict[str, Any]]:
    return await _get_json(
        f"/api/v1/manifest/{version_id}/search", params={"q": keyword}
    )


async def get_manifest_detail(version_id: int, asset_name: str) -> dict[str, Any]:
    return await _get_json(
        f"/api/v1/manifest/{version_id}/detail", params={"asset_name": asset_name}
    )


async def list_manifest_children(
    version_id: int, directory: str | None = None
) -> list[dict[str, Any]]:
    params = {"dir": directory} if directory else None
    return await _get_json(f"/api/v1/manifest/{version_id}/children", params=params)


async def search_files(keyword: str) -> list[dict[str, Any]]:
    return await _get_json("/api/v1/files", params={"path": keyword})


async def list_files(path: str) -> dict[str, Any]:
    return await _get_json(f"/api/v1/files/{quote(path, safe='')}")


async def get_item_demand(item_name: str) -> dict[str, Any]:
    return await _get_json(f"/api/v1/item/{quote(item_name, safe='')}/demand")


async def filter_bundles(
    path: str | None = None, version_id: int | None = None
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {}
    if path is not None:
        params["path"] = path
    if version_id is not None:
        params["version"] = version_id
    return await _get_json("/api/v1/bundle", params=params)


async def get_bundle(bundle_id: int) -> dict[str, Any]:
    return await _get_json(f"/api/v1/bundle/{bundle_id}")


async def launch_container(
    client_version: str,
    res_version: str,
    prev_client_version: str,
    prev_res_version: str,
    include: str | None = None,
    exclude: str | None = None,
) -> dict[str, Any]:
    payload = {
        "client_version": client_version,
        "res_version": res_version,
        "prev_client_version": prev_client_version,
        "prev_res_version": prev_res_version,
        "include": include,
        "exclude": exclude,
    }
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            _api_url("/api/v1/docker/launch"),
            headers={"torappu-auth": torappu_config.torappu_auth_token or ""},
            json=payload,
        )
    resp.raise_for_status()
    return resp.json()
