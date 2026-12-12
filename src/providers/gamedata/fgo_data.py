"""FGO 游戏解包数据抽象层与 Atlas Academy 实现。

对外暴露统一的 ``FGODataProvider`` 协议：本期使用 Atlas Academy 公共接口
（支持 JP / CN / NA）；后续接入 Mooncell 自建数据接口时只需实现同一协议并
切换配置，无需改动 Worker 工具与提示词。
"""

import time
from typing import Any, Literal, Protocol

import httpx
from nonebot import get_plugin_config
from pydantic import BaseModel, ConfigDict, Field

from src.providers.settings import register

Region = Literal["JP", "CN", "NA"]
_INDEX_TTL = 3600.0


class GamedataConfig(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    fgo_provider: Literal["atlas_academy"] = "atlas_academy"
    """FGO 解包数据源后端（当前为 atlas_academy，后续可扩展自建接口）"""
    atlas_base_url: str = "https://api.atlasacademy.io"
    """Atlas Academy API 根地址"""
    default_fgo_region: Region = "JP"
    """未指定区服时默认查询的 FGO 区服（JP / CN / NA）"""
    timeout: float = Field(default=30.0, gt=0)
    """游戏数据接口请求超时（秒）"""
    proxy: str | None = None
    """访问外部游戏数据接口的可选代理"""


class _RootConfig(BaseModel):
    gamedata: GamedataConfig = Field(default_factory=GamedataConfig)


gamedata_config = register(
    "gamedata",
    GamedataConfig,
    title="游戏解包数据源",
    description="FGO (Atlas Academy / 未来自建接口) 等 Wiki 编辑所用解包数据源配置",
    env=lambda: get_plugin_config(_RootConfig).gamedata,
)


def normalize_region(region: str | None) -> Region:
    raw = (region or gamedata_config.default_fgo_region).strip().upper()
    aliases: dict[str, Region] = {
        "JP": "JP",
        "日服": "JP",
        "日": "JP",
        "CN": "CN",
        "国服": "CN",
        "B服": "CN",
        "NA": "NA",
        "美服": "NA",
        "EN": "NA",
    }
    return aliases.get(raw, gamedata_config.default_fgo_region)


class FGODataProvider(Protocol):
    async def search_servants(
        self, query: str, *, region: Region = "JP", limit: int = 10
    ) -> list[dict[str, Any]]: ...

    async def get_servant(
        self, identifier: int | str, *, region: Region = "JP"
    ) -> dict[str, Any]: ...

    async def search_craft_essences(
        self, query: str, *, region: Region = "JP", limit: int = 10
    ) -> list[dict[str, Any]]: ...

    async def get_craft_essence(
        self, identifier: int | str, *, region: Region = "JP"
    ) -> dict[str, Any]: ...

    async def search_events(
        self, query: str, *, region: Region = "JP", limit: int = 10
    ) -> list[dict[str, Any]]: ...

    async def get_quest(
        self, quest_id: int, *, region: Region = "JP"
    ) -> dict[str, Any]: ...

    async def search_items(
        self, query: str, *, region: Region = "JP", limit: int = 10
    ) -> list[dict[str, Any]]: ...


def _compact_servant(raw: dict[str, Any]) -> dict[str, Any]:
    """把 Atlas Academy 庞大的 nice/servant JSON 压缩成适合 LLM 核对的精简结构。"""
    skills = [
        {
            "num": s.get("num"),
            "id": s.get("id"),
            "name": s.get("name"),
            "ruby": s.get("ruby"),
            "detail": s.get("detail"),
            "unmodifiedDetail": s.get("unmodifiedDetail"),
            "coolDown": s.get("coolDown"),
            "strengthStatus": s.get("strengthStatus"),
            "priority": s.get("priority"),
            "condQuestId": s.get("condQuestId"),
            "functions": [
                {
                    "funcType": fn.get("funcType"),
                    "funcTargetType": fn.get("funcTargetType"),
                    "funcTargetTeam": fn.get("funcTargetTeam"),
                    "buffs": [b.get("name") for b in fn.get("buffs", [])[:4]],
                    "svals": fn.get("svals"),
                }
                for fn in s.get("functions", [])
            ],
        }
        for s in raw.get("skills", [])
    ]
    nps = [
        {
            "id": np.get("id"),
            "name": np.get("name"),
            "ruby": np.get("ruby"),
            "rank": np.get("rank"),
            "type": np.get("type"),
            "card": np.get("card"),
            "detail": np.get("detail"),
            "strengthStatus": np.get("strengthStatus"),
            "npDistribution": np.get("npDistribution"),
            "functions": [
                {
                    "funcType": fn.get("funcType"),
                    "funcTargetType": fn.get("funcTargetType"),
                    "buffs": [b.get("name") for b in fn.get("buffs", [])[:4]],
                    "svals": fn.get("svals"),
                    "svals2": fn.get("svals2"),
                    "svals3": fn.get("svals3"),
                    "svals4": fn.get("svals4"),
                    "svals5": fn.get("svals5"),
                }
                for fn in np.get("functions", [])
            ],
        }
        for np in raw.get("noblePhantasms", [])
    ]
    passives = [
        {"name": p.get("name"), "detail": p.get("detail")}
        for p in raw.get("classPassive", [])
    ]
    append_skills = [
        {
            "num": a.get("num"),
            "name": (a.get("skill") or {}).get("name"),
            "detail": (a.get("skill") or {}).get("detail"),
        }
        for a in raw.get("appendPassive", [])
    ]

    def _compact_mats(mats: dict[str, Any] | None) -> dict[str, Any]:
        if not isinstance(mats, dict):
            return {}
        return {
            stage: {
                "qp": info.get("qp"),
                "items": [
                    {
                        "name": (item.get("item") or {}).get("name"),
                        "id": (item.get("item") or {}).get("id"),
                        "amount": item.get("amount"),
                    }
                    for item in info.get("items", [])
                ],
            }
            for stage, info in mats.items()
            if isinstance(info, dict)
        }

    return {
        "id": raw.get("id"),
        "collectionNo": raw.get("collectionNo"),
        "name": raw.get("name"),
        "originalName": raw.get("originalName"),
        "className": raw.get("className"),
        "rarity": raw.get("rarity"),
        "cost": raw.get("cost"),
        "lvMax": raw.get("lvMax"),
        "atkBase": raw.get("atkBase"),
        "atkMax": raw.get("atkMax"),
        "hpBase": raw.get("hpBase"),
        "hpMax": raw.get("hpMax"),
        "cards": raw.get("cards"),
        "hitsDistribution": raw.get("hitsDistribution"),
        "starGen": raw.get("starGen"),
        "starAbsorb": raw.get("starAbsorb"),
        "instantDeathChance": raw.get("instantDeathChance"),
        "gender": raw.get("gender"),
        "attribute": raw.get("attribute"),
        "traits": [t.get("name") for t in raw.get("traits", [])],
        "skills": skills,
        "noblePhantasms": nps,
        "classPassive": passives,
        "appendPassive": append_skills,
        "ascensionMaterials": _compact_mats(raw.get("ascensionMaterials")),
        "skillMaterials": _compact_mats(raw.get("skillMaterials")),
        "appendSkillMaterials": _compact_mats(raw.get("appendSkillMaterials")),
    }


def _compact_equip(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": raw.get("id"),
        "collectionNo": raw.get("collectionNo"),
        "name": raw.get("name"),
        "originalName": raw.get("originalName"),
        "rarity": raw.get("rarity"),
        "cost": raw.get("cost"),
        "lvMax": raw.get("lvMax"),
        "atkBase": raw.get("atkBase"),
        "atkMax": raw.get("atkMax"),
        "hpBase": raw.get("hpBase"),
        "hpMax": raw.get("hpMax"),
        "skills": [
            {
                "name": s.get("name"),
                "detail": s.get("detail"),
                "condLimitCount": s.get("condLimitCount"),
            }
            for s in raw.get("skills", [])
        ],
        "profile": (raw.get("profile") or {}).get("comments", [{}])[0].get("comment")
        if (raw.get("profile") or {}).get("comments")
        else None,
    }


class AtlasAcademyProvider:
    """Atlas Academy FGO 解包数据源（含索引内存缓存）。"""

    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, Any]] = {}

    async def _get_json(
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> Any:
        url = httpx.URL(gamedata_config.atlas_base_url).join(path)
        async with httpx.AsyncClient(
            timeout=gamedata_config.timeout,
            proxy=gamedata_config.proxy,
            follow_redirects=True,
        ) as client:
            resp = await client.get(url, params=params)
        resp.raise_for_status()
        return resp.json()

    async def _cached_export(
        self, region: Region, filename: str
    ) -> list[dict[str, Any]]:
        key = f"{region}:{filename}"
        now = time.monotonic()
        if (hit := self._cache.get(key)) is not None and now - hit[0] < _INDEX_TTL:
            return hit[1]
        data = await self._get_json(f"/export/{region}/{filename}")
        if not isinstance(data, list):
            return []
        self._cache[key] = (now, data)
        return data

    def _match_entries(
        self,
        items: list[dict[str, Any]],
        query: str,
        limit: int,
        *,
        fields: tuple[str, ...] = ("name", "originalName", "className"),
    ) -> list[dict[str, Any]]:
        needle = query.strip().lower()
        exact: list[dict[str, Any]] = []
        partial: list[dict[str, Any]] = []
        for item in items:
            if needle.isdigit() and needle in {
                str(item.get("id", "")),
                str(item.get("collectionNo", "")),
            }:
                exact.append(item)
                continue
            hay = " ".join(str(item.get(f, "") or "") for f in fields).lower()
            if needle == str(item.get("name", "")).lower():
                exact.append(item)
            elif needle in hay:
                partial.append(item)
        return (exact + partial)[: max(1, min(limit, 30))]

    async def _cross_search_cn_ids(
        self,
        jp_items: list[dict[str, Any]],
        filename: str,
        query: str,
        limit: int,
        *,
        fields: tuple[str, ...] = ("name", "originalName"),
    ) -> list[dict[str, Any]]:
        """在 JP 区用中文名搜索时，借助 CN 索引按 ID 反查对应 JP 条目。"""
        cn_items = await self._cached_export("CN", filename)
        cn_hits = self._match_entries(cn_items, query, limit, fields=fields)
        if not cn_hits:
            return []
        jp_by_id = {item.get("id"): item for item in jp_items}
        matched: list[dict[str, Any]] = []
        for hit in cn_hits:
            if (jp_item := jp_by_id.get(hit.get("id"))) is not None:
                matched.append({**jp_item, "cnName": hit.get("name")})
        return matched

    async def search_servants(
        self, query: str, *, region: Region = "JP", limit: int = 10
    ) -> list[dict[str, Any]]:
        items = await self._cached_export(region, "basic_servant.json")
        matched = self._match_entries(items, query, limit)
        # 若在 JP 搜中文或英文名没命中，依次补查 CN 索引（按 ID 映射回 JP）与英文索引
        if not matched and region == "JP":
            matched = await self._cross_search_cn_ids(
                items, "basic_servant.json", query, limit
            )
        if not matched and region == "JP":
            en_items = await self._cached_export("JP", "basic_servant_lang_en.json")
            matched = self._match_entries(en_items, query, limit)
        return [
            {
                "id": it.get("id"),
                "collectionNo": it.get("collectionNo"),
                "name": it.get("name"),
                "cnName": it.get("cnName"),
                "originalName": it.get("originalName"),
                "className": it.get("className"),
                "rarity": it.get("rarity"),
            }
            for it in matched
        ]

    async def get_servant(
        self, identifier: int | str, *, region: Region = "JP"
    ) -> dict[str, Any]:
        ident = str(identifier).strip()
        if not ident.isdigit():
            hits = await self.search_servants(ident, region=region, limit=1)
            if not hits:
                raise LookupError(f"在 {region} 区未找到从者：{identifier}")
            ident = str(hits[0]["id"])
        raw = await self._get_json(f"/nice/{region}/servant/{ident}")
        return _compact_servant(raw)

    async def search_craft_essences(
        self, query: str, *, region: Region = "JP", limit: int = 10
    ) -> list[dict[str, Any]]:
        items = await self._cached_export(region, "basic_equip.json")
        matched = self._match_entries(
            items, query, limit, fields=("name", "originalName")
        )
        if not matched and region == "JP":
            matched = await self._cross_search_cn_ids(
                items, "basic_equip.json", query, limit
            )
        if not matched and region == "JP":
            en_items = await self._cached_export("JP", "basic_equip_lang_en.json")
            matched = self._match_entries(
                en_items, query, limit, fields=("name", "originalName")
            )
        return [
            {
                "id": it.get("id"),
                "collectionNo": it.get("collectionNo"),
                "name": it.get("name"),
                "cnName": it.get("cnName"),
                "originalName": it.get("originalName"),
                "rarity": it.get("rarity"),
            }
            for it in matched
        ]

    async def get_craft_essence(
        self, identifier: int | str, *, region: Region = "JP"
    ) -> dict[str, Any]:
        ident = str(identifier).strip()
        if not ident.isdigit():
            hits = await self.search_craft_essences(ident, region=region, limit=1)
            if not hits:
                raise LookupError(f"在 {region} 区未找到礼装：{identifier}")
            ident = str(hits[0]["id"])
        raw = await self._get_json(f"/nice/{region}/equip/{ident}")
        return _compact_equip(raw)

    async def search_events(
        self, query: str, *, region: Region = "JP", limit: int = 10
    ) -> list[dict[str, Any]]:
        items = await self._cached_export(region, "basic_event.json")
        matched = self._match_entries(
            items, query, limit, fields=("name", "shortName", "type")
        )
        return [
            {
                "id": it.get("id"),
                "name": it.get("name"),
                "type": it.get("type"),
                "startedAt": it.get("startedAt"),
                "endedAt": it.get("endedAt"),
            }
            for it in matched
        ]

    async def get_quest(
        self, quest_id: int, *, region: Region = "JP"
    ) -> dict[str, Any]:
        raw = await self._get_json(f"/nice/{region}/quest/{quest_id}/1")
        return {
            "id": raw.get("id"),
            "name": raw.get("name"),
            "type": raw.get("type"),
            "consume": raw.get("consume"),
            "recommendLv": raw.get("recommendLv"),
            "bond": raw.get("bond"),
            "exp": raw.get("exp"),
            "qp": raw.get("qp"),
            "gifts": raw.get("gifts", [])[:15],
            "stages": [
                {
                    "wave": st.get("wave"),
                    "enemies": [
                        {
                            "name": en.get("name"),
                            "lv": en.get("lv"),
                            "hp": en.get("hp"),
                            "className": (en.get("svt") or {}).get("className"),
                        }
                        for en in st.get("enemies", [])
                    ],
                }
                for st in raw.get("stages", [])
            ],
        }

    async def search_items(
        self, query: str, *, region: Region = "JP", limit: int = 10
    ) -> list[dict[str, Any]]:
        items = await self._cached_export(region, "basic_item.json")
        matched = self._match_entries(items, query, limit, fields=("name", "detail"))
        return [
            {
                "id": it.get("id"),
                "name": it.get("name"),
                "type": it.get("type"),
                "detail": it.get("detail"),
            }
            for it in matched
        ]


_atlas = AtlasAcademyProvider()


def get_fgo_provider() -> FGODataProvider:
    """获取当前启用的 FGO 解包数据源实现。"""
    return _atlas
