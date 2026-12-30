"""用户提交链接的 SSRF 防护、流式有界下载与带代理支持的安全 HTTP 客户端。

- 直连模式：校验协议与域名、解析 DNS 拦截内网/保留地址，并在建连阶段绑定公网 IP，
  防止 DNS Rebinding；``curl_cffi`` 侧通过 ``CURLOPT_RESOLVE`` 做同样的 IP 绑定。
- 代理模式（配置 ``zssm_card_proxy`` 或 ``BROWSER_PROXY``）：每一跳请求与重定向仍执行
  静态 SSRF 校验（禁止内网字面 IP、localhost/内网后缀、非 http/https 协议与账号密码）；
  媒体下载额外限定在已支持的平台图床/CDN 域名后缀白名单内，并要求管理员配置的代理
  自身具备出口边界控制。
"""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
import ipaddress
import re
import socket
import ssl
from typing import Any

import certifi
import httpcore
import httpx

from .models import LinkCardError, MediaTooLarge, read_capped

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

MAX_REDIRECTS = 5
_DNS_TIMEOUT = 5.0
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h", "socks4", "socks4a"})
IMAGE_MAX_DOWNLOAD = 20 * 1024 * 1024
GIF_MAX_DOWNLOAD = 10 * 1024 * 1024

# 代理模式下允许下载图片/视频的平台 CDN 域名后缀白名单，防止恶意外部链接借代理探测内网
MEDIA_HOST_SUFFIXES: tuple[str, ...] = (
    "twimg.com",
    "sinaimg.cn",
    "weibocdn.com",
    "xhscdn.com",
    "hdslb.com",
    "redd.it",
    "redditmedia.com",
    "redditstatic.com",
    "ytimg.com",
    "ggpht.com",
    "googleusercontent.com",
    "imgur.com",
)

_BLOCKED_V4 = tuple(
    ipaddress.IPv4Network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.88.99.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/4",
        "240.0.0.0/4",
    )
)
_BLOCKED_V6 = tuple(
    ipaddress.IPv6Network(n)
    for n in (
        "::/96",
        "64:ff9b:1::/48",
        "100::/64",
        "2001::/23",
        "2001:db8::/32",
        "fc00::/7",
        "fe80::/10",
        "fec0::/10",
        "ff00::/8",
    )
)
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")

_BLOCKED_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".intranet",
    ".lan",
    ".home.arpa",
    ".svc",
    ".cluster.local",
)
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_HEX_PART = re.compile(r"0[xX][0-9a-fA-F]*")
_OCT_PART = re.compile(r"0[0-7]*")
_DEC_PART = re.compile(r"[1-9][0-9]*")


def validate_proxy(proxy: str | None) -> str | None:
    """校验代理地址格式（不向错误信息暴露凭证）。"""
    if not proxy:
        return None
    raw = proxy.strip()
    if not raw:
        return None
    try:
        parsed = httpx.URL(raw)
        scheme = parsed.scheme.lower()
        host = parsed.host
    except (httpx.InvalidURL, UnicodeError, ValueError) as exc:
        raise LinkCardError("代理地址格式无效") from exc
    if scheme not in _PROXY_SCHEMES or not host:
        raise LinkCardError("不支持的代理协议，请使用 http/https/socks5 代理")
    return raw


def is_allowed_host(host: str, suffixes: tuple[str, ...]) -> bool:
    """检查主机名是否命中指定后缀白名单（精确匹配或子域匹配）。"""
    clean = host.lower().removesuffix(".")
    return any(clean == s or clean.endswith(f".{s}") for s in suffixes)


def is_public_address(addr: IPAddress) -> bool:
    """判断 IP 是否为可公开路由的公网地址（会解包 IPv6 内嵌的 IPv4）。"""
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return is_public_address(addr.ipv4_mapped)
        if addr.sixtofour is not None:
            return is_public_address(addr.sixtofour)
        if addr in _NAT64:
            return is_public_address(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
        if any(addr in net for net in _BLOCKED_V6):
            return False
    elif any(addr in net for net in _BLOCKED_V4):
        return False
    return addr.is_global and not addr.is_multicast


def _legacy_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """解析浏览器接受的传统数字主机（如 ``2130706433``、``0x7f.1``、``0177.0.0.1``）"""
    parts = host.removesuffix(".").split(".")
    if not 1 <= len(parts) <= 4:
        return None
    nums: list[int] = []
    for part in parts:
        if _HEX_PART.fullmatch(part):
            nums.append(int(part[2:] or "0", 16))
        elif _OCT_PART.fullmatch(part):
            nums.append(int(part, 8))
        elif _DEC_PART.fullmatch(part):
            nums.append(int(part))
        else:
            return None
    *head, last = nums
    if any(n > 0xFF for n in head) or last >= 1 << (8 * (4 - len(head))):
        return None
    value = last
    for i, n in enumerate(head):
        value |= n << (8 * (3 - i))
    return ipaddress.IPv4Address(value)


def _literal_ip(host: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return _legacy_ipv4(host)


def _parse(url: str) -> httpx.URL:
    url = url.strip()
    if not _SCHEME_RE.match(url):
        url = "https://" + url
    try:
        return httpx.URL(url)
    except (httpx.InvalidURL, UnicodeError, ValueError) as exc:
        raise LinkCardError("链接格式不正确") from exc


def vet_static(
    parsed: httpx.URL, *, allowed_suffixes: tuple[str, ...] | None = None
) -> tuple[httpx.URL, str, IPAddress | None]:
    """静态校验 URL（不做 DNS 解析），返回 ``(规范化 URL, ASCII 主机名, 字面 IP)``。"""
    if parsed.scheme not in ("http", "https"):
        raise LinkCardError("只支持 http/https 链接")
    if parsed.userinfo:
        raise LinkCardError("链接中不能包含账号密码")
    try:
        host = parsed.raw_host.decode("ascii").lower().removesuffix(".")
    except (UnicodeError, ValueError) as exc:
        raise LinkCardError("链接域名格式不正确") from exc
    if not host:
        raise LinkCardError("链接缺少域名")
    ip = _literal_ip(host)
    if ip is not None:
        if not is_public_address(ip):
            raise LinkCardError("不允许访问内网或保留地址")
        if allowed_suffixes is not None:
            raise LinkCardError("不允许访问非白名单媒体地址")
        if host != ip.compressed:
            parsed = parsed.copy_with(host=ip.compressed)
        return parsed.copy_with(fragment=None), ip.compressed, ip
    if host == "localhost" or host.endswith(_BLOCKED_SUFFIXES) or "." not in host:
        raise LinkCardError("不允许访问内网或保留地址")
    if allowed_suffixes is not None and not is_allowed_host(host, allowed_suffixes):
        raise LinkCardError("不允许访问非白名单媒体地址")
    return parsed.copy_with(fragment=None), host, None


async def resolve_public(
    host: str, port: int, *, dns_timeout: float = _DNS_TIMEOUT
) -> list[IPAddress]:
    """解析域名并要求全部结果均为公网地址。"""
    ip = _literal_ip(host.strip("[]"))
    addrs = [ip] if ip is not None else await _resolve(host, port, dns_timeout)
    if not addrs:
        raise LinkCardError(f"无法解析域名 {host}")
    if not all(is_public_address(a) for a in addrs):
        raise LinkCardError("不允许访问内网或保留地址")
    return addrs


async def _resolve(host: str, port: int, dns_timeout: float) -> list[IPAddress]:
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(dns_timeout):
            infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, TimeoutError, UnicodeError) as exc:
        raise LinkCardError(f"无法解析域名 {host}") from exc
    return list(
        dict.fromkeys(
            ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]) for info in infos
        )
    )


async def check_url(url: str, *, proxy: str | None = None) -> str:
    """校验并规范化外部链接；直连模式下额外做公网 DNS 检查。"""
    valid_proxy = validate_proxy(proxy)
    parsed, host, ip = vet_static(_parse(url))
    if ip is None and not valid_proxy:
        await resolve_public(
            host, parsed.port or (443 if parsed.scheme == "https" else 80)
        )
    return str(parsed)


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    """建连时解析并校验公网 IP，再直接连接到已校验的 IP。"""

    def __init__(self) -> None:
        self._inner: httpcore.AsyncNetworkBackend = httpcore.AnyIOBackend()  # pyright: ignore[reportAttributeAccessIssue]

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - httpcore 接口签名
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addrs = await resolve_public(host, port, dns_timeout=timeout or _DNS_TIMEOUT)
        error: Exception | None = None
        for addr in addrs:
            try:
                return await self._inner.connect_tcp(
                    str(addr),
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        assert error is not None
        raise error


class GuardedTransport(httpx.AsyncHTTPTransport):
    """直连模式下的 SSRF 防护 Transport：每跳校验 URL 并绑定公网 IP。"""

    def __init__(self) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl.create_default_context(cafile=certifi.where()),
            max_connections=20,
            max_keepalive_connections=5,
            keepalive_expiry=5,
            network_backend=_GuardedBackend(),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        vet_static(request.url)
        return await super().handle_async_request(request)


class _ProxyGuardedTransport(httpx.AsyncHTTPTransport):
    """代理模式下的静态 SSRF 防护 Transport：拦截发往内网/保留目标的请求与重定向。"""

    def __init__(self, proxy: str) -> None:
        try:
            super().__init__(proxy=proxy)
        except (ImportError, ValueError) as exc:
            raise LinkCardError("代理初始化失败，请检查代理地址与依赖") from exc

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        vet_static(request.url)
        return await super().handle_async_request(request)


def guarded_client(
    *,
    request_timeout: float = 20.0,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
) -> httpx.AsyncClient:
    """面向第三方 URL 的安全 ``httpx.AsyncClient``。"""
    valid_proxy = validate_proxy(proxy)
    transport = (
        _ProxyGuardedTransport(valid_proxy) if valid_proxy else GuardedTransport()
    )
    return httpx.AsyncClient(
        transport=transport,
        follow_redirects=False,
        max_redirects=MAX_REDIRECTS,
        timeout=request_timeout,
        headers=headers,
        trust_env=False,
    )


@dataclass(slots=True)
class BoundedResponse:
    """有界流式请求的结果，包含状态码、最终地址、响应头、cookies 与截断标志。"""

    url: httpx.URL
    status_code: int
    headers: httpx.Headers
    cookies: httpx.Cookies
    content: bytes
    capped: bool
    encoding: str | None = None

    @property
    def is_redirect(self) -> bool:
        return self.status_code in _REDIRECT_STATUSES and "location" in self.headers

    @property
    def text(self) -> str:
        encoding = self.encoding or "utf-8"
        try:
            return self.content.decode(encoding, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")


async def bounded_request(
    client: httpx.AsyncClient,
    method: str,
    url: str | httpx.URL,
    *,
    max_bytes: int,
    deadline_s: float = 30.0,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    json: Any = None,
    follow_redirects: bool = True,
    allowed_suffixes: tuple[str, ...] | None = None,
) -> BoundedResponse:
    """执行带总超时、手动跳转校验（不缓冲 3xx 正文）和流式字节上限的 HTTP 请求。"""
    current = httpx.URL(url) if isinstance(url, str) else url
    cur_method = method.upper()
    cur_params = params
    cur_data = data
    cur_json = json

    async with asyncio.timeout(deadline_s):
        hops = MAX_REDIRECTS + 1 if follow_redirects else 1
        for _ in range(hops):
            vet_static(current, allowed_suffixes=allowed_suffixes)
            async with client.stream(
                cur_method,
                current,
                headers=headers,
                params=cur_params,
                data=cur_data,
                json=cur_json,
                follow_redirects=False,
            ) as resp:
                location = resp.headers.get("location")
                if (
                    follow_redirects
                    and resp.status_code in _REDIRECT_STATUSES
                    and location
                ):
                    # 不读取重定向响应体，直接关闭进入下一跳
                    current = resp.url.join(location)
                    cur_params = None
                    if resp.status_code == 303 or (
                        resp.status_code in (301, 302) and cur_method == "POST"
                    ):
                        cur_method = "GET"
                        cur_data = None
                        cur_json = None
                    continue
                body, capped = await read_capped(resp.aiter_bytes(), max_bytes)
                return BoundedResponse(
                    url=resp.url,
                    status_code=resp.status_code,
                    headers=resp.headers,
                    cookies=resp.cookies,
                    content=body,
                    capped=capped,
                    encoding=resp.charset_encoding,
                )
        raise LinkCardError("重定向次数过多")


@dataclass(slots=True)
class GuardedResponse:
    """来自 :func:`impersonated_stream` 的流式响应（响应头键名统一小写）。"""

    url: str
    status_code: int
    headers: dict[str, str]
    charset: str | None
    chunks: AsyncIterator[bytes]


@asynccontextmanager
async def impersonated_stream(
    url: str,
    *,
    request_timeout: float = 20.0,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
) -> AsyncGenerator[GuardedResponse]:
    """用 Chrome TLS 指纹发起流式 GET（小红书等反爬页面需要），逐跳做 SSRF 校验。"""
    from curl_cffi import AsyncSession, CurlOpt

    valid_proxy = validate_proxy(proxy)
    async with (
        asyncio.timeout(request_timeout * 3),
        AsyncSession(
            impersonate="chrome",
            trust_env=False,
            allow_redirects=False,
            timeout=request_timeout,
            proxy=valid_proxy,
        ) as session,
    ):
        for _ in range(MAX_REDIRECTS + 1):
            parsed, host, literal = vet_static(_parse(url))
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            addrs: list[IPAddress] | None = None
            curl_opts: dict[object, object] = {
                CurlOpt.PROTOCOLS_STR: "http,https",
                CurlOpt.REDIR_PROTOCOLS_STR: "http,https",
            }
            if not valid_proxy:
                addrs = (
                    [literal]
                    if literal is not None
                    else await resolve_public(host, port)
                )
                if literal is None:
                    curl_opts[CurlOpt.RESOLVE] = [
                        f"{host}:{port}:" + ",".join(_curl_addr(a) for a in addrs)
                    ]
            session.curl_options = curl_opts  # pyright: ignore[reportAttributeAccessIssue]
            async with session.stream("GET", str(parsed), headers=headers) as resp:
                if addrs is not None and _peer(resp.primary_ip) not in addrs:
                    raise LinkCardError("不允许访问内网或保留地址")
                location = resp.headers.get("location")
                if resp.status_code in _REDIRECT_STATUSES and location:
                    url = str(parsed.join(location))
                    continue
                yield GuardedResponse(
                    url=str(parsed),
                    status_code=resp.status_code,
                    headers={
                        k.lower(): v for k, v in resp.headers.items() if v is not None
                    },
                    charset=resp.charset_encoding,
                    chunks=resp.aiter_content(),
                )
                return
        raise LinkCardError("重定向次数过多")


async def download(
    url: str,
    max_bytes: int = IMAGE_MAX_DOWNLOAD,
    *,
    referer: str | None = None,
    proxy: str | None = None,
    request_timeout: float = 45.0,
    allowed_suffixes: tuple[str, ...] | None = None,
) -> bytes:
    """通过 SSRF 防护客户端有界下载第三方图片/媒体，带总超时与 3xx 零缓冲。"""
    valid_proxy = validate_proxy(proxy)
    # 代理模式下启用平台图床白名单，避免外部图片 URL 借代理探测内网
    suffixes = (
        allowed_suffixes
        if allowed_suffixes is not None
        else (MEDIA_HOST_SUFFIXES if valid_proxy else None)
    )
    headers = {"User-Agent": "Mozilla/5.0"}
    if referer:
        headers["Referer"] = referer
    async with guarded_client(
        request_timeout=min(request_timeout, 20.0), proxy=valid_proxy
    ) as client:
        resp = await bounded_request(
            client,
            "GET",
            url,
            max_bytes=max_bytes,
            deadline_s=request_timeout,
            headers=headers,
            follow_redirects=True,
            allowed_suffixes=suffixes,
        )
    if resp.status_code >= 400:
        raise httpx.HTTPStatusError(
            f"HTTP {resp.status_code}",
            request=httpx.Request("GET", resp.url),
            response=httpx.Response(resp.status_code),
        )
    if resp.capped:
        raise MediaTooLarge(f"文件太大（超过 {max_bytes // 1024 // 1024}MB）")
    return resp.content


def _curl_addr(addr: IPAddress) -> str:
    return f"[{addr.compressed}]" if addr.version == 6 else addr.compressed


def _peer(primary_ip: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(primary_ip.split("%", 1)[0])
    except ValueError:
        return None
