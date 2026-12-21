import asyncio
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache, partial
from io import BytesIO
import math
from pathlib import Path
from typing import Literal, TypeGuard

from httpx import AsyncClient
from nonebot import logger, require
from nonebot.utils import run_sync
from nonebot_plugin_alconna.uniseg import Image as UniImage
from nonebot_plugin_alconna.uniseg import Text as UniText
from PIL import Image, ImageDraw, ImageFont, ImageOps
from PIL.Image import Image as PILImage
from yarl import URL

from src.plugins.bison.plugin_config import plugin_config

from .http import http_client

_SUPPRESS_PIC_MERGE: ContextVar[bool] = ContextVar(
    "bison_suppress_pic_merge", default=False
)

_GRID_MAX_ITEMS = 9
_GRID_BG_COLOR = (255, 255, 255)
_GRID_SURFACE_COLOR = (246, 247, 248)
_GRID_BORDER_COLOR = (227, 229, 231, 255)
_GRID_BADGE_BG = (24, 25, 28, 165)
_GRID_OVERFLOW_BG = (24, 25, 28, 138)
_GRID_DOWNLOAD_CONCURRENCY = 6
_GRID_DOWNLOAD_TIMEOUT = 15.0
_GRID_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
_GRID_MAX_OUTPUT_BYTES = 4 * 1024 * 1024

_HOST_REFERERS: tuple[tuple[str, str], ...] = (
    ("hdslb.com", "https://www.bilibili.com/"),
    ("bilibili.com", "https://www.bilibili.com/"),
    ("bilivideo.com", "https://www.bilibili.com/"),
    ("sinaimg.cn", "https://weibo.com/"),
    ("weibo.com", "https://weibo.com/"),
    ("weibo.cn", "https://weibo.com/"),
    ("126.net", "https://music.163.com/"),
    ("163.com", "https://music.163.com/"),
)

_CJK_FONT_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/sarasa-gothic/SarasaUiSC-SemiBold.ttf",
    "/usr/share/fonts/sarasa-gothic/Sarasa-SemiBold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
)


@contextmanager
def suppress_pic_merge() -> Iterator[None]:
    """在当前上下文内跳过 ``pic_merge``，保留原始多图交给下游（如官 Q 九宫格）渲染。"""
    token = _SUPPRESS_PIC_MERGE.set(True)
    try:
        yield
    finally:
        _SUPPRESS_PIC_MERGE.reset(token)


async def pic_url_to_image(data: str | bytes, http_client: AsyncClient) -> PILImage:
    pic_buffer = BytesIO()
    if isinstance(data, str):
        res = await http_client.get(data)
        pic_buffer.write(res.content)
    else:
        pic_buffer.write(data)
    return Image.open(pic_buffer)


def _check_image_square(size: tuple[int, int]) -> bool:
    return abs(size[0] - size[1]) / size[0] < 0.05


async def pic_merge(
    pics: list[str | bytes], http_client: AsyncClient
) -> list[str | bytes]:
    if _SUPPRESS_PIC_MERGE.get() or len(pics) < 3:
        return pics

    _pic_url_to_image = partial(pic_url_to_image, http_client=http_client)

    first_image = await _pic_url_to_image(pics[0])
    if not _check_image_square(first_image.size):
        return pics
    images: list[PILImage] = [first_image]
    # first row
    for i in range(1, 3):
        cur_img = await _pic_url_to_image(pics[i])
        if not _check_image_square(cur_img.size):
            return pics
        if cur_img.size[1] != images[0].size[1]:  # height not equal
            return pics
        images.append(cur_img)
    _tmp = 0
    x_coord = [0]
    for i in range(3):
        _tmp += images[i].size[0]
        x_coord.append(_tmp)
    y_coord = [0, first_image.size[1]]

    async def process_row(row: int) -> bool:
        if len(pics) < (row + 1) * 3:
            return False
        row_first_img = await _pic_url_to_image(pics[row * 3])
        if not _check_image_square(row_first_img.size):
            return False
        if row_first_img.size[0] != images[0].size[0]:
            return False
        image_row: list[PILImage] = [row_first_img]
        for i in range(row * 3 + 1, row * 3 + 3):
            cur_img = await _pic_url_to_image(pics[i])
            if not _check_image_square(cur_img.size):
                return False
            if cur_img.size[1] != row_first_img.size[1]:
                return False
            if cur_img.size[0] != images[i % 3].size[0]:
                return False
            image_row.append(cur_img)
        images.extend(image_row)
        y_coord.append(y_coord[-1] + row_first_img.size[1])
        return True

    if await process_row(1):
        matrix = (3, 2)
    else:
        matrix = (3, 1)
    if await process_row(2):
        matrix = (3, 3)
    logger.info("trigger merge image")
    target = Image.new("RGB", (x_coord[-1], y_coord[-1]))
    for y in range(matrix[1]):
        for x in range(matrix[0]):
            target.paste(
                images[y * matrix[0] + x],
                (x_coord[x], y_coord[y], x_coord[x + 1], y_coord[y + 1]),
            )
    target_io = BytesIO()
    target.save(target_io, "JPEG")
    pics = pics[matrix[0] * matrix[1] :]
    pics.insert(0, target_io.getvalue())

    return pics


def is_pics_mergable(imgs: Sequence) -> TypeGuard[list[str | bytes]]:
    if any(not isinstance(img, str | bytes) for img in imgs):
        return False

    url = [URL(img) for img in imgs if isinstance(img, str)]
    return all(u.scheme in ("http", "https") for u in url)


def to_image(data: str | bytes | Path | BytesIO) -> UniImage:
    """把平台给出的各种图片形态包成 uniseg 的 Image

    saa 的 Image 能直接吃下 url/bytes/Path，uniseg 需要显式区分，统一在这里处理。
    """
    match data:
        case bytes() | BytesIO():
            return UniImage(raw=data)
        case Path():
            return UniImage(path=data)
        case str():
            return UniImage(url=data)
        case _:
            raise TypeError(f"不支持的图片类型: {type(data)}")


def _referer_for_url(url: str) -> str | None:
    host = (URL(url).host or "").lower()
    for suffix, referer in _HOST_REFERERS:
        if host == suffix or host.endswith(f".{suffix}"):
            return referer
    return None


def _is_valid_image(data: bytes) -> bool:
    try:
        with Image.open(BytesIO(data)) as im:
            w, h = im.size
        return w > 0 and h > 0
    except Exception:
        return False


@lru_cache(maxsize=8)
def _rounded_rect_mask(size: int, radius: int) -> PILImage:
    scale = 4
    hi = Image.new("L", (size * scale, size * scale), 0)
    draw = ImageDraw.Draw(hi)
    draw.rounded_rectangle(
        (0, 0, size * scale - 1, size * scale - 1),
        radius=radius * scale,
        fill=255,
    )
    return hi.resize((size, size), Image.Resampling.LANCZOS)


@lru_cache(maxsize=8)
def _rounded_border_overlay(size: int, radius: int, width: int = 1) -> PILImage:
    scale = 4
    hi = Image.new("RGBA", (size * scale, size * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(hi)
    draw.rounded_rectangle(
        (0, 0, size * scale - 1, size * scale - 1),
        radius=radius * scale,
        outline=_GRID_BORDER_COLOR,
        width=width * scale,
    )
    return hi.resize((size, size), Image.Resampling.LANCZOS)


@lru_cache(maxsize=16)
def _load_badge_font(
    size: int, *, cjk: bool = False
) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, bool]:
    if cjk:
        for path in _CJK_FONT_CANDIDATES:
            if Path(path).is_file():
                try:
                    return ImageFont.truetype(path, size=size), True
                except OSError:
                    continue
    return ImageFont.load_default(size=size), False


def _prepare_grid_tile(raw: bytes, cell_size: int) -> tuple[PILImage, str | None]:
    with Image.open(BytesIO(raw)) as opened:
        is_animated = (
            bool(getattr(opened, "is_animated", False))
            and getattr(opened, "n_frames", 1) > 1
        )
        im: PILImage = opened
        if not is_animated:
            im = ImageOps.exif_transpose(im)
        w, h = im.size
        aspect = h / w
        is_long = aspect >= 2.2 or (w / h) >= 3.0
        if aspect >= 2.0:
            centering = (0.5, 0.0)
        elif aspect >= 1.35:
            centering = (0.5, 0.2)
        else:
            centering = (0.5, 0.5)

        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            rgb = Image.new("RGB", rgba.size, _GRID_SURFACE_COLOR)
            rgb.paste(rgba, mask=rgba.getchannel("A"))
        else:
            rgb = im.convert("RGB")

        tile = ImageOps.fit(
            rgb,
            (cell_size, cell_size),
            method=Image.Resampling.LANCZOS,
            centering=centering,
        )

    badge = "GIF" if is_animated else ("LONG" if is_long else None)
    return tile, badge


def _draw_corner_badge(tile_rgba: PILImage, kind: str) -> None:
    cell_size = tile_rgba.size[0]
    font_size = max(18, cell_size // 16)
    if kind == "LONG":
        font, has_cjk = _load_badge_font(font_size, cjk=True)
        label = "长图" if has_cjk else "LONG"
    else:
        font, _ = _load_badge_font(font_size, cjk=False)
        label = kind

    overlay = Image.new("RGBA", tile_rgba.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    bbox = draw.textbbox((0, 0), label, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad_x = max(10, font_size // 2)
    pad_y = max(5, font_size // 4)
    pw, ph = tw + pad_x * 2, th + pad_y * 2
    margin = max(10, cell_size // 30)
    x1, y1 = cell_size - margin, cell_size - margin
    x0, y0 = x1 - pw, y1 - ph
    draw.rounded_rectangle(
        (x0, y0, x1, y1), radius=max(6, ph // 4), fill=_GRID_BADGE_BG
    )
    tx = x0 + (pw - tw) / 2 - bbox[0]
    ty = y0 + (ph - th) / 2 - bbox[1]
    draw.text((tx, ty), label, fill=(255, 255, 255, 255), font=font)
    tile_rgba.alpha_composite(overlay)


def _draw_overflow_overlay(tile_rgba: PILImage, overflow: int) -> None:
    cell_size = tile_rgba.size[0]
    overlay = Image.new("RGBA", tile_rgba.size, _GRID_OVERFLOW_BG)
    draw = ImageDraw.Draw(overlay)
    font_size = max(48, cell_size // 4)
    font, _ = _load_badge_font(font_size, cjk=False)
    label = f"+{overflow}"
    stroke = max(1, font_size // 40)
    bbox = draw.textbbox((0, 0), label, font=font, stroke_width=stroke)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    tx = (cell_size - tw) / 2 - bbox[0]
    ty = (cell_size - th) / 2 - bbox[1]
    draw.text(
        (tx, ty),
        label,
        fill=(255, 255, 255, 255),
        font=font,
        stroke_width=stroke,
        stroke_fill=(255, 255, 255, 255),
    )
    tile_rgba.alpha_composite(overlay)


def render_pic_grid(images: Sequence[bytes], *, overflow: int = 0) -> bytes:
    """参考 B 站动态九宫格样式，将多张图片渲染为一张圆角缩略图拼图（JPEG 字节）。

    布局规则（与 B 站动态相册一致）：
    - 2 张：2×1
    - 3 张：3×1
    - 4 张：2×2
    - 5~6 张：3×2
    - 7~9 张：3×3
    - 超过 9 张：取前 9 张排成 3×3，第 9 格叠加 ``+N`` 提示
    """
    valid = [data for data in images if _is_valid_image(data)]
    if len(valid) < 2:
        raise ValueError("render_pic_grid 至少需要 2 张有效图片")

    shown = min(len(valid), _GRID_MAX_ITEMS)
    extra = overflow + max(0, len(valid) - _GRID_MAX_ITEMS)
    cols = 2 if shown in (2, 4) else 3
    rows = math.ceil(shown / cols)
    cell_size, gap, padding, radius = (
        (480, 10, 12, 16) if cols == 2 else (360, 8, 12, 12)
    )

    canvas_w = padding * 2 + cols * cell_size + (cols - 1) * gap
    canvas_h = padding * 2 + rows * cell_size + (rows - 1) * gap
    canvas = Image.new("RGB", (canvas_w, canvas_h), _GRID_BG_COLOR)
    mask = _rounded_rect_mask(cell_size, radius)
    border = _rounded_border_overlay(cell_size, radius)

    for idx, raw in enumerate(valid[:shown]):
        try:
            tile_rgb, badge = _prepare_grid_tile(raw, cell_size)
        except Exception as e:
            logger.warning(f"九宫格第 {idx + 1} 张图片解码失败，已跳过: {e}")
            remaining = [*valid[:idx], *valid[idx + 1 :]]
            return render_pic_grid(remaining, overflow=overflow)
        tile_rgba = tile_rgb.convert("RGBA")
        if extra > 0 and idx == shown - 1:
            _draw_overflow_overlay(tile_rgba, extra)
        elif badge is not None:
            _draw_corner_badge(tile_rgba, badge)
        tile_rgba.alpha_composite(border)

        col = idx % cols
        row = idx // cols
        x = padding + col * (cell_size + gap)
        y = padding + row * (cell_size + gap)
        canvas.paste(tile_rgba.convert("RGB"), (x, y), mask)

    out = BytesIO()
    canvas.save(out, format="JPEG", quality=90, optimize=True, subsampling=0)
    if out.tell() <= _GRID_MAX_OUTPUT_BYTES:
        return out.getvalue()

    out = BytesIO()
    canvas.save(out, format="JPEG", quality=82, optimize=True)
    return out.getvalue()


async def _read_uni_image_bytes(
    seg: UniImage, client: AsyncClient, sem: asyncio.Semaphore
) -> bytes | None:
    if seg.raw is not None:
        return seg.raw_bytes
    if seg.path is not None:
        try:
            return await run_sync(Path(seg.path).read_bytes)()
        except OSError as e:
            logger.warning(f"读取本地图片失败 {seg.path}: {e}")
            return None
    if not seg.url:
        return None

    url = f"https:{seg.url}" if seg.url.startswith("//") else seg.url
    headers = {"Referer": ref} if (ref := _referer_for_url(url)) else None
    try:
        async with sem, client.stream("GET", url, headers=headers) as resp:
            resp.raise_for_status()
            chunks: list[bytes] = []
            size = 0
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if size > _GRID_MAX_DOWNLOAD_BYTES:
                    logger.warning(f"图片体积超过上限，跳过: {url}")
                    return None
                chunks.append(chunk)
            return b"".join(chunks)
    except Exception as e:
        logger.warning(f"下载图片用于九宫格拼接失败 {url}: {e}")
        return None


async def merge_uni_images_to_grid(images: Sequence[UniImage]) -> UniImage:
    """将多张 uniseg Image 下载并渲染为一张 B 站动态风格九宫格缩略图。

    最多拉取并展示 9 张，超出部分在第 9 格显示 ``+N``；部分下载失败时自动跳过并
    从后续图片补位；有效图片不足 2 张时回退为单图，避免整条推送失败。
    """
    if len(images) <= 1:
        return images[0]

    sem = asyncio.Semaphore(_GRID_DOWNLOAD_CONCURRENCY)
    loaded: list[tuple[UniImage, bytes]] = []
    cursor = 0

    async with http_client(
        follow_redirects=True, timeout=_GRID_DOWNLOAD_TIMEOUT
    ) as client:
        while len(loaded) < _GRID_MAX_ITEMS and cursor < len(images):
            need = _GRID_MAX_ITEMS - len(loaded)
            batch = images[cursor : cursor + need]
            cursor += len(batch)
            raws = await asyncio.gather(
                *(_read_uni_image_bytes(seg, client, sem) for seg in batch)
            )
            for seg, raw in zip(batch, raws, strict=True):
                if raw and _is_valid_image(raw):
                    loaded.append((seg, raw))

    overflow = max(0, len(images) - cursor)
    if len(loaded) >= 2:
        try:
            grid_bytes = await run_sync(render_pic_grid)(
                [raw for _, raw in loaded], overflow=overflow
            )
            return UniImage(raw=grid_bytes, mimetype="image/jpeg", name="grid.jpg")
        except Exception as e:
            logger.opt(exception=e).warning("渲染九宫格缩略图失败，回退为首图")
            return loaded[0][0]
    if len(loaded) == 1:
        return loaded[0][0]

    logger.warning("所有图片下载或解码失败，官 Q 推送回退为原始首图")
    return images[0]


async def text_to_image(text: UniText) -> UniImage:
    """使用 htmlrender 将 uniseg 的 Text 渲染为 Image"""
    if not plugin_config.bison_use_pic:
        raise ValueError("请启用 bison_use_pic")
    require("nonebot_plugin_htmlrender")
    from nonebot_plugin_htmlrender import render_text

    render_data = await render_text(text.text)
    return UniImage(raw=render_data.data)


async def capture_html(
    url: str,
    selector: str,
    goto_timeout: float = 0,
    type: Literal["jpeg", "png"] = "png",
    quality: int | None = None,
    wait_until: Literal["commit", "domcontentloaded", "load", "networkidle"]
    | None = None,
    viewport: dict = {"width": 1024, "height": 990},
    device_scale_factor: int = 2,
    **page_kwargs,
) -> bytes | None:
    """
    将给定的url网页的指定CSS选择器部分渲染成图片

    goto_timeout: 直接透传给 playwright 的 ``page.goto``，单位毫秒，0 表示不限时。
    它只管打开页面这一步，要给整个渲染过程设上限请在调用侧用 ``asyncio.timeout``。
    """
    from src.providers.playwright import get_new_page

    assert url
    async with get_new_page(
        device_scale_factor=device_scale_factor, viewport=viewport, **page_kwargs
    ) as page:
        await page.goto(url, timeout=goto_timeout, wait_until=wait_until)
        pic_data = await page.locator(selector).screenshot(
            type=type,
            quality=quality,
        )
        return pic_data
