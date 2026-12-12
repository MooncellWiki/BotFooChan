"""供 Wiki Worker 与 Super 使用的通用网页/PDF 正文提取工具。

优先用轻量 ``httpx`` + BeautifulSoup 提取纯文本，遇到空白/JS 渲染页面时可选回退到
项目自带的远程 Playwright 浏览器。
"""

from io import BytesIO
from urllib.parse import urlparse

from bs4 import BeautifulSoup
import httpx
from nonebot import logger
import pymupdf

from src.providers.playwright import get_browser, get_proxy_settings

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}
_MAX_PDF_BYTES = 15 * 1024 * 1024


def _validate_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"只支持 http/https 链接：{url!r}")
    return url.strip()


def _extract_html_text(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    lines = [line.strip() for line in soup.get_text("\n").splitlines()]
    return "\n".join(line for line in lines if line)


async def fetch_webpage(
    url: str, *, max_chars: int = 12000, use_browser: bool = False
) -> str:
    """读取网页正文，超长时截断。"""
    target = _validate_url(url)
    text = ""
    if not use_browser:
        async with httpx.AsyncClient(
            timeout=25.0, headers=_HEADERS, follow_redirects=True
        ) as client:
            resp = await client.get(target)
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "").lower()
            if "application/pdf" in ctype:
                return _extract_pdf_bytes(resp.content, max_chars=max_chars)
            if "application/json" in ctype or "text/plain" in ctype:
                text = resp.text.strip()
            else:
                text = _extract_html_text(resp.text)

    if use_browser or len(text) < 120:
        try:
            browser = await get_browser()
            context = await browser.new_context(proxy=get_proxy_settings())
            try:
                page = await context.new_page()
                await page.goto(target, timeout=45000, wait_until="domcontentloaded")
                body = await page.query_selector("body")
                rendered = (await body.inner_text()).strip() if body else ""
                if len(rendered) > len(text):
                    text = rendered
            finally:
                await context.close()
        except Exception as e:
            if not text:
                raise RuntimeError(f"浏览器打开链接失败：{e}") from e
            logger.opt(exception=e).debug(
                f"Playwright 回退抓取 {target} 失败，沿用静态正文"
            )

    if len(text) > max_chars:
        return text[:max_chars] + "\n...[网页内容过长已截断]"
    return text or "（页面未提取到文本内容）"


def _extract_pdf_bytes(
    raw: bytes, *, max_chars: int = 12000, max_pages: int = 20
) -> str:
    doc = pymupdf.open(stream=BytesIO(raw), filetype="pdf")
    try:
        chunks = [
            doc.load_page(idx).get_textpage().extractText()
            for idx in range(min(len(doc), max_pages))
        ]
    finally:
        doc.close()
    text = "\n".join(chunks).strip()
    if len(text) > max_chars:
        return text[:max_chars] + "\n...[PDF 内容过长已截断]"
    return text or "（PDF 未提取到文本内容）"


async def fetch_pdf(url: str, *, max_chars: int = 12000, max_pages: int = 20) -> str:
    """下载并提取 PDF 正文。"""
    target = _validate_url(url)
    buf = BytesIO()
    total = 0
    async with (
        httpx.AsyncClient(
            timeout=45.0, headers=_HEADERS, follow_redirects=True
        ) as client,
        client.stream("GET", target) as resp,
    ):
        resp.raise_for_status()
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > _MAX_PDF_BYTES:
                raise ValueError("PDF 文件超过 15MB 限制")
            buf.write(chunk)
    return _extract_pdf_bytes(buf.getvalue(), max_chars=max_chars, max_pages=max_pages)
