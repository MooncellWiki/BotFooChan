"""PRTS / 明日方舟 Torappu（ak-asset-storage）数据源与配置。

保留原 ``torappu`` 配置段名，复用已有 ``TORAPPU_API_URL`` / ``TORAPPU_AUTH_TOKEN``
以及数据库中的配置与 WebUI 运维页。底层模型与异步客户端由
``scripts/gen_torappu_client.py`` 根据 ``torappu_openapi.json`` 自动生成。
"""

from collections.abc import Sequence
from typing import Any

from nonebot import get_plugin_config
from pydantic import BaseModel, ConfigDict, Field

from src.providers.settings import register

from .torappu_client_gen import TorappuApiClient as TorappuApiClient
from .torappu_models_gen import AssetDirInfo as AssetDirInfo
from .torappu_models_gen import AssetEntry as AssetEntry
from .torappu_models_gen import AssetMappingDetails as AssetMappingDetails
from .torappu_models_gen import AssetSearchResults as AssetSearchResults
from .torappu_models_gen import BundleDetails as BundleDetails
from .torappu_models_gen import BundleListResponse as BundleListResponse
from .torappu_models_gen import DockerLaunchRequest as DockerLaunchRequest
from .torappu_models_gen import DockerLaunchResponse as DockerLaunchResponse
from .torappu_models_gen import Health as Health
from .torappu_models_gen import ManifestNode as ManifestNode
from .torappu_models_gen import VersionDetails as VersionDetails
from .torappu_models_gen import VersionSummary as VersionSummary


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


def get_client() -> TorappuApiClient:
    return TorappuApiClient(
        torappu_config.torappu_api_url,
        auth_token=torappu_config.torappu_auth_token,
    )


def find_version(versions: Sequence[VersionSummary], key: str) -> int | None:
    """按版本 ID 或 res 版本号查找，返回列表下标。"""
    for index, version in enumerate(versions):
        if key in (str(version.id), version.res_version):
            return index
    return None


async def resolve_version(key: str | None = None) -> VersionSummary:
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


async def get_health() -> Health:
    return await get_client().health()


async def list_versions() -> list[VersionSummary]:
    return await get_client().list_version()


async def get_version_detail(version_id: int) -> VersionDetails:
    return await get_client().get_version(version_id)


async def search_manifest(version_id: int, keyword: str) -> list[ManifestNode]:
    return await get_client().search_manifest(version_id, q=keyword)


async def get_manifest_detail(version_id: int, asset_name: str) -> AssetMappingDetails:
    return await get_client().get_manifest_detail(version_id, asset_name=asset_name)


async def list_manifest_children(
    version_id: int, directory: str | None = None
) -> list[ManifestNode]:
    return await get_client().list_manifest_children(version_id, dir=directory)


async def search_files(
    keyword: str, *, prefix: str | None = None, limit: int | None = None
) -> AssetSearchResults:
    return await get_client().search_assets_by_path(
        path=keyword, prefix=prefix, limit=limit
    )


async def list_files(path: str) -> AssetDirInfo:
    return await get_client().list_asset(path.strip("/"))


async def get_item_demand(item_name: str) -> dict[str, dict[str, Any]]:
    data = await get_client().get_item_demand(item_name)
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected item demand payload type: {type(data).__name__}")
    return data


async def filter_bundles(
    path: str | None = None,
    version_id: int | None = None,
    *,
    limit: int | None = None,
    cursor: str | None = None,
) -> BundleListResponse:
    return await get_client().filter_bundle(
        path=path, version=version_id, limit=limit, cursor=cursor
    )


async def get_bundle(bundle_id: int) -> BundleDetails:
    return await get_client().get_bundle(bundle_id)


async def launch_container(
    client_version: str,
    res_version: str,
    prev_client_version: str,
    prev_res_version: str,
    include: str | None = None,
    exclude: str | None = None,
) -> DockerLaunchResponse:
    body = DockerLaunchRequest(
        client_version=client_version,
        res_version=res_version,
        prev_client_version=prev_client_version,
        prev_res_version=prev_res_version,
        include=include,
        exclude=exclude,
    )
    return await get_client().launch_container(body, request_timeout=60.0)
