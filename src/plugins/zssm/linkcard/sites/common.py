"""站点适配器共用的有界流式请求与 JSON 提取工具。"""

import json
import re
from typing import Any

import httpx
from nonebot import logger

from src.plugins.zssm.linkcard.models import MAX_HTML_BYTES, MB, LinkCardError
from src.plugins.zssm.linkcard.ssrf import BoundedResponse, bounded_request

API_USER_AGENT = "botfoochan/1.0 (+https://github.com/MooncellWiki/BotFooChan)"
API_HEADERS = {"User-Agent": API_USER_AGENT}
MAX_JSON_BYTES = 16 * MB
_DEFAULT_DEADLINE_S = 25.0


async def main_request(
    client: httpx.AsyncClient,
    method: str,
    url: str | httpx.URL,
    what: str,
    *,
    max_bytes: int = MAX_JSON_BYTES,
    deadline_s: float = _DEFAULT_DEADLINE_S,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    json_body_arg: Any = None,
    follow_redirects: bool = True,
) -> BoundedResponse | None:
    """发起主请求，返回任意状态码的有界响应；网络或超时异常记日志并返回 None。"""
    try:
        return await bounded_request(
            client,
            method,
            url,
            max_bytes=max_bytes,
            deadline_s=deadline_s,
            headers=headers,
            params=params,
            data=data,
            json=json_body_arg,
            follow_redirects=follow_redirects,
        )
    except (httpx.HTTPError, TimeoutError, LinkCardError) as exc:
        logger.warning(f"{what} failed: {exc!r}")
        return None


async def optional_get(
    client: httpx.AsyncClient,
    url: str | httpx.URL,
    what: str,
    *,
    max_bytes: int = MAX_HTML_BYTES,
    deadline_s: float = _DEFAULT_DEADLINE_S,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
) -> BoundedResponse | None:
    """发起辅助 GET 请求，仅在 HTTP 200 且未超字节上限时返回响应。"""
    resp = await main_request(
        client,
        "GET",
        url,
        what,
        max_bytes=max_bytes,
        deadline_s=deadline_s,
        headers=headers,
        params=params,
    )
    if resp is None or resp.status_code != 200 or resp.capped:
        return None
    return resp


async def optional_json(
    client: httpx.AsyncClient,
    method: str,
    url: str | httpx.URL,
    what: str,
    *,
    max_bytes: int = MAX_JSON_BYTES,
    deadline_s: float = _DEFAULT_DEADLINE_S,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json_body_arg: Any = None,
) -> Any:
    resp = await main_request(
        client,
        method,
        url,
        what,
        max_bytes=max_bytes,
        deadline_s=deadline_s,
        headers=headers,
        params=params,
        json_body_arg=json_body_arg,
    )
    if resp is None or resp.status_code != 200 or resp.capped:
        return None
    if (data := parse_json(resp.content)) is None:
        logger.warning(f"{what} answered non-JSON")
    return data


def json_body(
    resp: BoundedResponse | None,
    *,
    any_status: bool = False,
) -> Any:
    if resp is None or (resp.status_code != 200 and not any_status):
        return None
    if resp.capped:
        logger.warning(f"answer of {resp.url.host} dropped: exceeded size limit")
        return None
    return parse_json(resp.content)


def parse_json(text: str | bytes) -> Any:
    try:
        return json.loads(text)
    except ValueError, RecursionError:
        return None


def embedded_json(html: str, marker: re.Pattern[str]) -> Any:
    """提取页面里紧跟在 ``marker`` 之后的第一个 JSON 对象。"""
    match = marker.search(html)
    if match is None:
        return None
    try:
        return json.JSONDecoder().raw_decode(html, match.end())[0]
    except ValueError, RecursionError:
        return None
