"""卡片图片预加载、HTML 模板渲染与 ``nonebot-plugin-htmlrender`` 截图输出。"""

import asyncio
import base64
from dataclasses import dataclass, field
import io
from pathlib import Path
import re
from urllib.parse import urljoin

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from markupsafe import Markup, escape
from nonebot import logger
from nonebot_plugin_htmlrender import ResourcePolicy, render_html
from PIL import Image, ImageOps

from .content import Content
from .models import fmt_duration
from .ssrf import IMAGE_MAX_DOWNLOAD, download

CARD_WIDTH = 600
CARD_DPR = 2.0
_CARD_MAX_DEVICE_HEIGHT = 12000  # 6000 CSS px @ 2x DPR
_MAX_IMAGE_PIXELS = 40_000_000
_PHOTO_SIDE = 1200
_AVATAR_SIDE = 96
_URL_CHARS = 36
_MARKED = re.compile(
    r"https?://[^\s<>\"'，。！？、（）」』]+|(?<![\w@/])@[\w-]{1,30}|#\w+#|(?<![\w#&/])#\w+"
)
_PIC_SEMAPHORE = asyncio.Semaphore(4)

_env = Environment(
    loader=FileSystemLoader(Path(__file__).parent),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


@dataclass(slots=True)
class Pictures:
    """按 ``Content.entries()`` 顺序保存已转码的 JPEG 字节；加载失败位置为 None。"""

    avatars: list[bytes | None] = field(default_factory=list)
    photos: list[list[bytes | None]] = field(default_factory=list)


async def load_pictures(content: Content, *, proxy: str | None = None) -> Pictures:
    """并发下载卡片头像与配图，并统一缩放转码为 JPEG（受并发度与像素上限约束）。"""
    entries = content.entries()
    # 微博图床无站点 Referer 会返回 403
    site = urljoin(content.main.post.url, "/")
    avatars = await asyncio.gather(
        *(_jpeg(e.post.avatar, _AVATAR_SIDE, site, proxy=proxy) for e in entries)
    )
    photos = await asyncio.gather(
        *(
            asyncio.gather(
                *(_jpeg(m.url, _PHOTO_SIDE, site, proxy=proxy) for m in e.photos)
            )
            for e in entries
        )
    )
    return Pictures(list(avatars), [list(p) for p in photos])


async def _jpeg(
    url: str, side: int, referer: str, *, proxy: str | None = None
) -> bytes | None:
    if not url:
        return None
    try:
        async with _PIC_SEMAPHORE:
            data = await download(url, IMAGE_MAX_DOWNLOAD, referer=referer, proxy=proxy)
            return await asyncio.to_thread(_shrink, data, side)
    except Exception as exc:
        logger.warning(f"card picture {url} failed: {exc!r}")
        return None


def _shrink(data: bytes, side: int) -> bytes:
    with Image.open(io.BytesIO(data)) as img:
        if img.width * img.height > _MAX_IMAGE_PIXELS:
            raise ValueError(f"image too large: {img.width}x{img.height}")
        if img.format == "JPEG":
            img.draft("RGB", (side, side * 2))
        picture = ImageOps.exif_transpose(img)
        picture.thumbnail((side, side * 2), Image.Resampling.LANCZOS)
        if picture.mode in ("RGBA", "LA") or (
            picture.mode == "P" and "transparency" in picture.info
        ):
            rgba = picture.convert("RGBA")
            flat = Image.new("RGB", rgba.size, "white")
            flat.paste(rgba, mask=rgba.getchannel("A"))
        else:
            flat = picture.convert("RGB")
    out = io.BytesIO()
    flat.save(out, "JPEG", quality=88)
    return out.getvalue()


def _src(jpeg: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()


def _marked(text: str) -> Markup:
    """转义正文并对链接（自动缩短）、@提及与 #话题着色。"""
    out, end = Markup(), 0
    for m in _MARKED.finditer(text):
        shown = m.group()
        if shown.startswith("http"):
            shown = re.sub(r"^https?://(www\.)?", "", shown)
            shown = shown if len(shown) <= _URL_CHARS else shown[:_URL_CHARS] + "…"
        out += escape(text[end : m.start()]) + Markup(
            '<span class="link">{}</span>'
        ).format(shown)
        end = m.end()
    return out + escape(text[end:])


_env.filters |= {
    "src": _src,
    "marked": _marked,
    "clock": lambda seconds: fmt_duration(round(seconds)),
}


def page(content: Content, pictures: Pictures, bot_name: str) -> str:
    """将卡片内容与 base64 图片拼成可直接截图的完整 HTML。"""
    entries = content.entries()
    shown = {
        # 被拦截的帖子从未让模型审过头像；未审图片也不予渲染
        id(e): {
            "avatar": avatar if not e.withheld else None,
            "photos": [] if e.photos_unreviewed else photos,
        }
        for e, avatar, photos in zip(
            entries, pictures.avatars, pictures.photos, strict=True
        )
    }
    return _env.get_template("card.html.j2").render(
        card=content,
        pictures=lambda e: shown[id(e)],
        bot_name=bot_name,
    )


def _cap_height(png: bytes) -> bytes:
    with Image.open(io.BytesIO(png)) as img:
        if img.height <= _CARD_MAX_DEVICE_HEIGHT:
            return png
        cropped = img.crop((0, 0, img.width, _CARD_MAX_DEVICE_HEIGHT))
        out = io.BytesIO()
        cropped.save(out, "PNG")
        return out.getvalue()


async def render_card_png(content: Content, pictures: Pictures, bot_name: str) -> bytes:
    """使用项目内置的 ``nonebot-plugin-htmlrender`` 将卡片渲染为 PNG 字节流。"""
    html = page(content, pictures, bot_name)
    rendered = await render_html(
        html,
        width=CARD_WIDTH,
        device_pixel_ratio=CARD_DPR,
        resource_policy=ResourcePolicy.OFF,
    )
    return await asyncio.to_thread(_cap_height, rendered.data)
