"""站点路由与帖子读取入口：识别支持制卡的链接并按站点分发抓取。"""

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial

from curl_cffi.requests.exceptions import RequestException as CurlRequestError
from curl_cffi.requests.exceptions import Timeout as CurlTimeout
import httpx
from nonebot import logger

from src.plugins.zssm.linkcard.models import (
    CardReader,
    CardTarget,
    LinkCardError,
    Post,
    ReaderFn,
)
from src.plugins.zssm.linkcard.ssrf import check_url, guarded_client

from . import bilibili, reddit, weibo, x, xiaohongshu, youtube

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)
_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
_DEADLINE_TIMEOUTS = 3

_CARDS: dict[str, CardReader] = {
    **dict.fromkeys(x.HOSTS, CardReader(x.card_key, x.card)),
    **dict.fromkeys(weibo.HOSTS, CardReader(weibo.card_key, weibo.card)),
    **dict.fromkeys(
        xiaohongshu.HOSTS, CardReader(xiaohongshu.card_key, xiaohongshu.card)
    ),
    **dict.fromkeys(
        xiaohongshu.SHORT_LINK_HOSTS,
        CardReader(xiaohongshu.short_link_key, xiaohongshu.short_link),
    ),
    **dict.fromkeys(bilibili.VIDEO_HOSTS, CardReader(bilibili.card_key, bilibili.card)),
    **dict.fromkeys(
        bilibili.SHORT_LINK_HOSTS,
        CardReader(bilibili.short_link_key, bilibili.short_link),
    ),
    **dict.fromkeys(reddit.HOSTS, CardReader(reddit.card_key, reddit.card)),
    **dict.fromkeys(youtube.HOSTS, CardReader(youtube.card_key, youtube.card)),
}


def card_reader(url: httpx.URL) -> CardReader | None:
    try:
        host = url.host.lower()
    except UnicodeError, ValueError:
        return None
    return _CARDS.get(host)


def card_target(link: str) -> CardTarget | None:
    """识别链接对应的卡片目标（容忍省略 ``https://`` 的裸链接）；不支持时返回 None。"""
    cleaned = link.strip().strip("<>()（）[]【】《》\"'「」『』,，。！？；;:")
    if not cleaned:
        return None
    try:
        url = httpx.URL(cleaned if "://" in cleaned else f"https://{cleaned}")
        reader = card_reader(url)
        key = reader.key(url) if reader is not None else None
    except httpx.InvalidURL, UnicodeError, ValueError:
        return None
    return CardTarget(str(url), key) if key is not None else None


async def read_post(
    url: str,
    *,
    proxy: str | None = None,
    x_bearer_token: str | None = None,
    request_timeout: float = 20.0,
) -> Post:
    """抓取目标链接对应的结构化 :class:`Post`（自动展开短链并做 SSRF 校验）。"""

    def pick(target: httpx.URL) -> ReaderFn | None:
        host = target.host.lower()
        if host in x.HOSTS:
            return partial(x.card, proxy=proxy, bearer_token=x_bearer_token)
        if host in xiaohongshu.HOSTS:
            return partial(xiaohongshu.card, proxy=proxy)
        reader = card_reader(target)
        return reader.read if reader is not None else None

    with _network_errors():
        async with guarded_client(
            request_timeout=request_timeout, headers=_HEADERS, proxy=proxy
        ) as client:
            _, post = await _route(
                client,
                await check_url(url, proxy=proxy),
                pick,
                request_timeout,
                proxy=proxy,
            )
    if post is None:
        raise LinkCardError("它不是能做成卡片的内容，或者现在读不到")
    return post


@contextmanager
def _network_errors() -> Iterator[None]:
    try:
        yield
    except httpx.TooManyRedirects as exc:
        raise LinkCardError("重定向次数过多") from exc
    except (httpx.TimeoutException, CurlTimeout, TimeoutError) as exc:
        raise LinkCardError("网页加载超时") from exc
    except (httpx.HTTPError, CurlRequestError) as exc:
        raise LinkCardError("网页无法访问") from exc


async def _route(
    client: httpx.AsyncClient,
    url: str,
    pick: Callable[[httpx.URL], ReaderFn | None],
    timeout_s: float,
    *,
    proxy: str | None = None,
) -> tuple[str, Post | None]:
    for _ in range(3):
        reader = pick(httpx.URL(url))
        if reader is None:
            break
        result = await _adapt(reader, client, url, timeout_s)
        if not isinstance(result, str):
            return url, result
        url = await check_url(result, proxy=proxy)
    return url, None


async def _adapt(
    adapter: ReaderFn, client: httpx.AsyncClient, url: str, timeout_s: float
) -> Post | str | None:
    try:
        async with asyncio.timeout(timeout_s * _DEADLINE_TIMEOUTS):
            return await adapter(client, httpx.URL(url))
    except LinkCardError, httpx.HTTPError, TimeoutError:
        raise
    except Exception as exc:
        logger.warning(f"site adapter failed on {httpx.URL(url).host}: {exc!r}")
        return None
