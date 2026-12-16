"""能不能好好说话（拼音首字母缩写查询）数据源。

保留原 ``nbnhhsh`` 配置段名，由 ``chat`` 统一以工具方式按需调用。
"""

from typing import Any

import httpx
from nonebot import get_plugin_config
from pydantic import BaseModel, ConfigDict, field_validator

from src.providers.settings import register

DEFAULT_API_ENDPOINT = "https://lab.magiconch.com"


class NbnhhshConfig(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    nbnhhsh_api_endpoint: str = DEFAULT_API_ENDPOINT
    """接口地址"""
    nbnhhsh_split_char: str = "，"
    """多个释义之间的分隔符"""

    @field_validator("nbnhhsh_api_endpoint", mode="before")
    @classmethod
    def _default_endpoint(cls, value: object) -> object:
        if value is None or value == "":
            return DEFAULT_API_ENDPOINT
        return value


nbnhhsh_config = register(
    "nbnhhsh",
    NbnhhshConfig,
    title="能不能好好说话",
    description="拼音首字母缩写查询",
    env=lambda: get_plugin_config(NbnhhshConfig),
)


async def guess_raw(text: str) -> list[dict[str, Any]]:
    headers = {
        "user-agent": (
            "Mozilla/5.0 (Linux; Android 10; MIX 3) AppleWebKit/537.36 (KHTML, like"
            " Gecko) Chrome/86.0.4240.99 Mobile Safari/537.36"
        ),
        "referer": "https://lab.magiconch.com/nbnhhsh/",
    }
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            httpx.URL(nbnhhsh_config.nbnhhsh_api_endpoint).join("/api/nbnhhsh/guess"),
            headers=headers,
            json={"text": text},
        )
        resp.raise_for_status()
        data = resp.json()
    return data if isinstance(data, list) else []


async def guess_abbr(text: str) -> str:
    """查询拼音首字母缩写并返回格式化释义。"""
    rows = await guess_raw(text)
    if not rows:
        return "未找到相关缩写释义"
    lines: list[str] = []
    for item in rows:
        candidates = item.get("trans") or item.get("inputting") or []
        meaning = nbnhhsh_config.nbnhhsh_split_char.join(candidates) or "暂无翻译"
        lines.append(f"{item.get('name', text)}：{meaning}")
    return "\n".join(lines)
