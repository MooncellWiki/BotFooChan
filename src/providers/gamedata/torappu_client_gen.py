# Auto-generated from src/providers/gamedata/torappu_openapi.json.
# DO NOT EDIT MANUALLY.
# Regenerate with: uv run python scripts/gen_torappu_client.py [--fetch]

"""PRTS Torappu（ak-asset-storage）强类型异步客户端（自动生成）。"""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import quote as _quote

import httpx
from pydantic import TypeAdapter

from .torappu_models_gen import (
    AssetDirInfo,
    AssetMappingDetails,
    AssetSearchResults,
    BundleDetails,
    BundleListResponse,
    CharacterCategory,
    DiffPage,
    DockerLaunchRequest,
    DockerLaunchResponse,
    ExploreResponse,
    FilePage,
    Health,
    LauncherDiff,
    LauncherRelease,
    ManifestNode,
    ReleasePage,
    StoryResourceListResponse,
    StoryResourceType,
    StoryResourceUsageResponse,
    VersionDetails,
    VersionSummary,
)

_ADAPTER_LIST_BUNDLEDETAILS = TypeAdapter(list[BundleDetails])
_ADAPTER_LIST_LAUNCHERDIFF = TypeAdapter(list[LauncherDiff])
_ADAPTER_LIST_MANIFESTNODE = TypeAdapter(list[ManifestNode])
_ADAPTER_LIST_VERSIONSUMMARY = TypeAdapter(list[VersionSummary])


class TorappuApiClient:
    """PRTS Torappu（ak-asset-storage）OpenAPI 异步客户端。"""

    def __init__(
        self,
        base_url: str,
        *,
        auth_token: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = base_url
        self.auth_token = auth_token
        self.timeout = timeout

    def _url(self, path: str) -> httpx.URL:
        return httpx.URL(self.base_url).join(path)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        auth: bool = False,
        request_timeout: float | None = None,
    ) -> httpx.Response:
        query = (
            {k: v for k, v in params.items() if v is not None}
            if params is not None
            else None
        )
        headers = {"torappu-auth": self.auth_token or ""} if auth else None
        async with httpx.AsyncClient(
            timeout=self.timeout if request_timeout is None else request_timeout
        ) as client:
            resp = await client.request(
                method,
                self._url(path),
                params=query,
                json=json_body,
                headers=headers,
            )
        resp.raise_for_status()
        return resp

    async def health(
        self,
        *,
        request_timeout: float | None = None,
    ) -> Health:
        _resp = await self._request(
            "GET", "/api/v1/_health", request_timeout=request_timeout
        )
        return Health.model_validate(_resp.json())

    async def ping(
        self,
        *,
        request_timeout: float | None = None,
    ) -> Health:
        _resp = await self._request(
            "GET", "/api/v1/_ping", request_timeout=request_timeout
        )
        return Health.model_validate(_resp.json())

    async def filter_bundle(
        self,
        *,
        path: str | None = None,
        hash: str | None = None,
        file: int | None = None,
        version: int | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        request_timeout: float | None = None,
    ) -> BundleListResponse:
        _params: dict[str, Any] = {
            "path": path,
            "hash": hash,
            "file": file,
            "version": version,
            "limit": limit,
            "cursor": cursor,
        }
        _resp = await self._request(
            "GET", "/api/v1/bundle", params=_params, request_timeout=request_timeout
        )
        return BundleListResponse.model_validate(_resp.json())

    async def bundle_history(
        self,
        *,
        path: str,
        request_timeout: float | None = None,
    ) -> list[BundleDetails]:
        _params: dict[str, Any] = {
            "path": path,
        }
        _resp = await self._request(
            "GET",
            "/api/v1/bundle/history",
            params=_params,
            request_timeout=request_timeout,
        )
        return _ADAPTER_LIST_BUNDLEDETAILS.validate_python(_resp.json())

    async def get_bundle(
        self,
        id: int,
        *,
        request_timeout: float | None = None,
    ) -> BundleDetails:
        _resp = await self._request(
            "GET",
            "/api/v1/bundle/" + _quote(f"{id}", safe=""),
            request_timeout=request_timeout,
        )
        return BundleDetails.model_validate(_resp.json())

    async def launch_container(
        self,
        body: DockerLaunchRequest,
        *,
        request_timeout: float | None = None,
    ) -> DockerLaunchResponse:
        _resp = await self._request(
            "POST",
            "/api/v1/docker/launch",
            json_body=body.model_dump(mode="json", by_alias=True),
            auth=True,
            request_timeout=request_timeout,
        )
        return DockerLaunchResponse.model_validate(_resp.json())

    async def search_assets_by_path(
        self,
        *,
        path: str,
        prefix: str | None = None,
        limit: int | None = None,
        request_timeout: float | None = None,
    ) -> AssetSearchResults:
        _params: dict[str, Any] = {
            "path": path,
            "prefix": prefix,
            "limit": limit,
        }
        _resp = await self._request(
            "GET", "/api/v1/files", params=_params, request_timeout=request_timeout
        )
        return AssetSearchResults.model_validate(_resp.json())

    async def list_asset(
        self,
        path: str,
        *,
        request_timeout: float | None = None,
    ) -> AssetDirInfo:
        _resp = await self._request(
            "GET",
            "/api/v1/files/" + _quote(f"{path}", safe=""),
            request_timeout=request_timeout,
        )
        return AssetDirInfo.model_validate(_resp.json())

    async def get_item_demand(
        self,
        item_name: str,
        *,
        request_timeout: float | None = None,
    ) -> Any:
        _resp = await self._request(
            "GET",
            "/api/v1/item/" + _quote(f"{item_name}", safe="") + "/demand",
            request_timeout=request_timeout,
        )
        return _resp.json()

    async def diff(
        self,
        *,
        from_: int,
        to: int,
        after: str | None = None,
        limit: int | None = None,
        request_timeout: float | None = None,
    ) -> DiffPage:
        _params: dict[str, Any] = {
            "from": from_,
            "to": to,
            "after": after,
            "limit": limit,
        }
        _resp = await self._request(
            "GET",
            "/api/v1/launcher/diff",
            params=_params,
            request_timeout=request_timeout,
        )
        return DiffPage.model_validate(_resp.json())

    async def diff_files(
        self,
        *,
        from_: int,
        to: int,
        request_timeout: float | None = None,
    ) -> list[LauncherDiff]:
        """Compare all files in a pair of launcher manifests, including unchanged
        paths.
        """
        _params: dict[str, Any] = {
            "from": from_,
            "to": to,
        }
        _resp = await self._request(
            "GET",
            "/api/v1/launcher/diff/files",
            params=_params,
            request_timeout=request_timeout,
        )
        return _ADAPTER_LIST_LAUNCHERDIFF.validate_python(_resp.json())

    async def list_releases(
        self,
        *,
        before: int | None = None,
        limit: int | None = None,
        pending: bool | None = None,
        request_timeout: float | None = None,
    ) -> ReleasePage:
        _params: dict[str, Any] = {
            "before": before,
            "limit": limit,
            "pending": pending,
        }
        _resp = await self._request(
            "GET",
            "/api/v1/launcher/releases",
            params=_params,
            request_timeout=request_timeout,
        )
        return ReleasePage.model_validate(_resp.json())

    async def get_release(
        self,
        id: int,
        *,
        request_timeout: float | None = None,
    ) -> LauncherRelease:
        _resp = await self._request(
            "GET",
            "/api/v1/launcher/releases/" + _quote(f"{id}", safe=""),
            request_timeout=request_timeout,
        )
        return LauncherRelease.model_validate(_resp.json())

    async def list_files(
        self,
        id: int,
        *,
        after: str | None = None,
        q: str | None = None,
        limit: int | None = None,
        request_timeout: float | None = None,
    ) -> FilePage:
        _params: dict[str, Any] = {
            "after": after,
            "q": q,
            "limit": limit,
        }
        _resp = await self._request(
            "GET",
            "/api/v1/launcher/releases/" + _quote(f"{id}", safe="") + "/files",
            params=_params,
            request_timeout=request_timeout,
        )
        return FilePage.model_validate(_resp.json())

    async def manifest(
        self,
        id: int,
        *,
        request_timeout: float | None = None,
    ) -> bytes:
        _resp = await self._request(
            "GET",
            "/api/v1/launcher/releases/" + _quote(f"{id}", safe="") + "/manifest",
            request_timeout=request_timeout,
        )
        return _resp.content

    async def list_manifest_children(
        self,
        version_id: int,
        *,
        dir: str | None = None,
        request_timeout: float | None = None,
    ) -> list[ManifestNode]:
        _params: dict[str, Any] = {
            "dir": dir,
        }
        _resp = await self._request(
            "GET",
            "/api/v1/manifest/" + _quote(f"{version_id}", safe="") + "/children",
            params=_params,
            request_timeout=request_timeout,
        )
        return _ADAPTER_LIST_MANIFESTNODE.validate_python(_resp.json())

    async def get_manifest_detail(
        self,
        version_id: int,
        *,
        asset_name: str,
        request_timeout: float | None = None,
    ) -> AssetMappingDetails:
        _params: dict[str, Any] = {
            "asset_name": asset_name,
        }
        _resp = await self._request(
            "GET",
            "/api/v1/manifest/" + _quote(f"{version_id}", safe="") + "/detail",
            params=_params,
            request_timeout=request_timeout,
        )
        return AssetMappingDetails.model_validate(_resp.json())

    async def search_manifest(
        self,
        version_id: int,
        *,
        q: str,
        request_timeout: float | None = None,
    ) -> list[ManifestNode]:
        _params: dict[str, Any] = {
            "q": q,
        }
        _resp = await self._request(
            "GET",
            "/api/v1/manifest/" + _quote(f"{version_id}", safe="") + "/search",
            params=_params,
            request_timeout=request_timeout,
        )
        return _ADAPTER_LIST_MANIFESTNODE.validate_python(_resp.json())

    async def get_story_resource_usages(
        self,
        *,
        type: StoryResourceType,
        id: str,
        limit: int | None = None,
        cursor: str | None = None,
        request_timeout: float | None = None,
    ) -> StoryResourceUsageResponse:
        _params: dict[str, Any] = {
            "type": type,
            "id": id,
            "limit": limit,
            "cursor": cursor,
        }
        _resp = await self._request(
            "GET",
            "/api/v1/story-resource-usages",
            params=_params,
            request_timeout=request_timeout,
        )
        return StoryResourceUsageResponse.model_validate(_resp.json())

    async def list_story_resources(
        self,
        *,
        type: StoryResourceType | None = None,
        q: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        request_timeout: float | None = None,
    ) -> StoryResourceListResponse:
        """Lists distinct resources with their script counts, keyed by ascending
        `(resource_type, listing id)` for cursor pagination. `type` filters and `q`
        substring-matches (case-insensitive) when given. Face-overlay characters
        list at body granularity (`base$body`, face suffix stripped); standalone
        full-image characters keep their resolved expression ids.
        """
        _params: dict[str, Any] = {
            "type": type,
            "q": q,
            "limit": limit,
            "cursor": cursor,
        }
        _resp = await self._request(
            "GET",
            "/api/v1/story-resources",
            params=_params,
            request_timeout=request_timeout,
        )
        return StoryResourceListResponse.model_validate(_resp.json())

    async def explore_story_resources(
        self,
        *,
        type: StoryResourceType,
        q: str | None = None,
        category: CharacterCategory | None = None,
        group_by: Literal["resource", "base"] | None = None,
        sort: Literal["id", "scriptCount"] | None = None,
        order: Literal["asc", "desc"] | None = None,
        page: int | None = None,
        page_size: int | None = None,
        focus: str | None = None,
        request_timeout: float | None = None,
    ) -> ExploreResponse:
        _params: dict[str, Any] = {
            "type": type,
            "q": q,
            "category": category,
            "groupBy": group_by,
            "sort": sort,
            "order": order,
            "page": page,
            "pageSize": page_size,
            "focus": focus,
        }
        _resp = await self._request(
            "GET",
            "/api/v1/story-resources/explore",
            params=_params,
            request_timeout=request_timeout,
        )
        return ExploreResponse.model_validate(_resp.json())

    async def list_version(
        self,
        *,
        request_timeout: float | None = None,
    ) -> list[VersionSummary]:
        _resp = await self._request(
            "GET", "/api/v1/version", request_timeout=request_timeout
        )
        return _ADAPTER_LIST_VERSIONSUMMARY.validate_python(_resp.json())

    async def get_version(
        self,
        id: int,
        *,
        request_timeout: float | None = None,
    ) -> VersionDetails:
        _resp = await self._request(
            "GET",
            "/api/v1/version/" + _quote(f"{id}", safe=""),
            request_timeout=request_timeout,
        )
        return VersionDetails.model_validate(_resp.json())

    async def get_files_by_version(
        self,
        id: int,
        *,
        request_timeout: float | None = None,
    ) -> list[BundleDetails]:
        _resp = await self._request(
            "GET",
            "/api/v1/version/" + _quote(f"{id}", safe="") + "/files",
            request_timeout=request_timeout,
        )
        return _ADAPTER_LIST_BUNDLEDETAILS.validate_python(_resp.json())
