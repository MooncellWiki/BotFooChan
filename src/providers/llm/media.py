"""把消息里的图片整理成模型能直接吃的多模态输入。

聊天平台给过来的图片形态不一：官方机器人给短时效 URL，飞书只给一个 image_key，
Discord 是附件，格式上还可能是模型不认的 BMP/TIFF，或者是多帧动图。这里统一成
「取字节 → 规整 / 动图抽帧拼图 → PreparedImage(BinaryContent)」：

- 取字节优先走 uniseg 的 :func:`image_fetch`（各适配器的差异它大多兜住了），
  失败再用 httpx 直连 URL 兜底（QQ 图床对 TLS 握手挑剔，需要放宽参数）。
  Discord 例外：uniseg 转出来的图片只有文件名、没有地址，改由适配器按消息段里的
  地址下载，顺带走上 ``DISCORD_PROXY``
- 静图规整保证媒体类型落在 JPEG/PNG/GIF/WebP 内，并把过大的图等比缩小；
- 动图（GIF / Animated WebP）参考 YggdrasilBot 抽帧方案：按时间间隔采样变化帧
  （最多 16 帧）拼成带帧号与秒数标注的网格图，让视觉模型能看懂动画内容而不只看首帧

限制与计费规则见 https://api-docs.deepseek.com/zh-cn/guides/vision
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from io import BytesIO
import itertools
import math
import ssl

import httpx
from nonebot import logger
from nonebot.adapters import Bot, Event
from nonebot.adapters.discord import Bot as DiscordBot
from nonebot.adapters.discord import MessageSegment as DiscordSegment
from nonebot.matcher import current_bot, current_event
from nonebot.utils import run_sync
from nonebot_plugin_alconna.uniseg import Image, image_fetch
from PIL import Image as PILImage
from PIL import ImageChops, ImageDraw, ImageFont, ImageSequence, ImageStat
from pydantic_ai import BinaryContent

MEDIA_TYPES = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "GIF": "image/gif",
    "WEBP": "image/webp",
}
"""模型认得的图片格式 -> 媒体类型，其余格式一律转码成 JPEG"""

MEDIA_TYPE_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
"""媒体类型 -> 文件扩展名（缓存落盘用）"""

MAX_EDGE = 2048
"""静图长边超过该像素数就等比缩小"""
MAX_BYTES = 2 * 1024 * 1024
"""单张图片超过该体积就转码成 JPEG。

多轮对话每轮都要把历史里的图片重发一遍，而模型侧本来就会缩到约 1300×1300~1568
等效像素，留着几 MB 的原图纯属浪费（单次请求体上限 48 MiB）。
"""
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
"""直连下载单张图片的最大允许体积，防止异常大图撑爆内存"""
DOWNLOAD_TIMEOUT = 30.0

# 动图抽帧拼图参数（参考 FYWinds/YggdrasilBot）
_SHEET_MAX_EDGE = 1568
_SHEET_MAX_FRAMES = 16
_SAMPLE_STEP_MS = 100
_HOLD_MS = 300
_CHANGE = 0.06
_MIN_CHANGE = 0.015
_MAX_DECODE_FRAMES = 600
_DEFAULT_FRAME_MS = 100
_SHEET_GAP = 4

type _FrameSample = tuple[int, int, PILImage.Image]


@dataclass(frozen=True, slots=True)
class PreparedImage:
    """规整后可直接喂给多模态模型的图片（动图会抽帧拼成网格图）"""

    content: BinaryContent
    times: tuple[float, ...] = ()
    """动图抽帧的时间点（秒）；静图为空"""
    duration: float = 0.0
    """动图总时长（秒）；静图为 0"""
    custom_note: str = ""
    """从磁盘缓存恢复时保留的动图说明（未保存帧时间明细时使用）"""

    @property
    def note(self) -> str:
        """动图拼图的阅读提示；静图为空串"""
        if self.custom_note:
            return self.custom_note
        if not self.times:
            return ""
        return (
            f"（动图，时长 {self.duration:.1f} 秒：按时间顺序抽了 {len(self.times)} 帧"
            "拼成一张，从左到右、从上到下看，每格左上角是帧号和秒数；这是同一个动画，"
            "不是多张图）"
        )


def _tls_context() -> ssl.SSLContext:
    """QQ 图床的证书链在默认握手参数下常谈不拢，放宽协议与加密套件"""
    context = ssl.create_default_context()
    context.options |= ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1 | ssl.OP_NO_TLSv1_3
    context.set_ciphers("HIGH:!aNULL:!MD5")
    return context


async def download_image(url: str, *, max_bytes: int = MAX_DOWNLOAD_BYTES) -> bytes:
    """直连下载一张图片，超过 ``max_bytes`` 立即中止"""
    async with (
        httpx.AsyncClient(verify=_tls_context(), follow_redirects=True) as client,
        client.stream("GET", url, timeout=DOWNLOAD_TIMEOUT) as response,
    ):
        response.raise_for_status()
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > max_bytes:
                raise ValueError(f"图片体积超过上限 {max_bytes} 字节")
            chunks.append(chunk)
    return b"".join(chunks)


def _flatten(frame: PILImage.Image) -> PILImage.Image:
    rgba = frame.convert("RGBA")
    out = PILImage.new("RGB", rgba.size, "white")
    out.paste(rgba, mask=rgba.getchannel("A"))
    return out


def _change(a: PILImage.Image, b: PILImage.Image) -> float:
    """将 64×64 缩略图切成 4×4 网格，取变化最大一格的平均 RGB 差值（0~1）"""
    diff = ImageChops.difference(a, b)
    cells = ((x, y, x + 16, y + 16) for x in range(0, 64, 16) for y in range(0, 64, 16))
    return max(sum(ImageStat.Stat(diff.crop(cell)).mean) / (3 * 255) for cell in cells)


def _samples(image: PILImage.Image) -> tuple[list[_FrameSample], int]:
    """按 ``_SAMPLE_STEP_MS`` 步长对动图采样，返回采样列表与总时长（毫秒）"""
    samples: list[_FrameSample] = []
    start = sample = 0
    for i, frame in enumerate(
        itertools.islice(ImageSequence.Iterator(image), _MAX_DECODE_FRAMES)
    ):
        ms = int(frame.info.get("duration") or 0)
        # 浏览器对 0~10ms 的异常 GIF 帧会按 100ms 播放
        end = start + (ms if ms > 10 else _DEFAULT_FRAME_MS)
        if sample < end:
            thumb = _flatten(frame).resize((64, 64), PILImage.Resampling.BILINEAR)
            samples.append((i, sample, thumb))
            sample += (
                (end - sample + _SAMPLE_STEP_MS - 1)
                // _SAMPLE_STEP_MS
                * _SAMPLE_STEP_MS
            )
        start = end
    return samples, start


def _changed(samples: list[_FrameSample]) -> list[_FrameSample]:
    """保留有明显变化、或有轻微变化且间隔达到 ``_HOLD_MS`` 的帧"""
    kept = [samples[0]]
    for sample in samples[1:]:
        diff = _change(sample[2], kept[-1][2])
        if diff >= _CHANGE or (
            diff >= _MIN_CHANGE and sample[1] - kept[-1][1] >= _HOLD_MS
        ):
            kept.append(sample)
    return kept


def _tile(frames: list[PILImage.Image], times: tuple[float, ...]) -> BinaryContent:
    """把抽出的关键帧拼成带帧号与秒数角标的网格图"""
    w, h = frames[0].size
    n = len(frames)
    cols = max(1, min(n, round(math.sqrt(n * h / w))))
    rows = math.ceil(n / cols)
    room = _SHEET_MAX_EDGE - _SHEET_GAP * (max(cols, rows) - 1)
    scale = min(1.0, room / (cols * w), room / (rows * h))
    cw, ch = max(1, int(w * scale)), max(1, int(h * scale))

    sheet = PILImage.new(
        "RGB",
        (cols * cw + (cols - 1) * _SHEET_GAP, rows * ch + (rows - 1) * _SHEET_GAP),
        (64, 64, 64),
    )
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=max(10, min(cw, ch) // 9))

    for k, (frame, t) in enumerate(zip(frames, times, strict=True)):
        x = (k % cols) * (cw + _SHEET_GAP)
        y = (k // cols) * (ch + _SHEET_GAP)
        tile = (
            frame.resize((cw, ch), PILImage.Resampling.LANCZOS)
            if scale < 1 or frame.size != (cw, ch)
            else frame
        )
        sheet.paste(tile, (x, y))
        label = f"{k + 1} {t:.1f}s"
        box = draw.textbbox((x + 3, y + 2), label, font=font)
        draw.rectangle((box[0] - 2, box[1] - 1, box[2] + 2, box[3] + 1), fill=(0, 0, 0))
        draw.text((x + 3, y + 2), label, fill=(255, 255, 255), font=font)

    buffer = BytesIO()
    sheet.save(buffer, format="PNG", optimize=True)
    if buffer.tell() <= MAX_BYTES:
        return BinaryContent(data=buffer.getvalue(), media_type="image/png")

    buffer = BytesIO()
    sheet.save(buffer, format="JPEG", quality=85)
    return BinaryContent(data=buffer.getvalue(), media_type="image/jpeg")


def _frame_sheet(image: PILImage.Image) -> PreparedImage | None:
    """对动图抽帧并拼网格图；画面几乎无变化时返回 None（退回单帧静图）"""
    samples, duration = _samples(image)
    kept = _changed(samples) if samples else []
    if len(kept) < 2:
        return None
    if len(kept) > _SHEET_MAX_FRAMES:
        last = len(kept) - 1
        kept = [
            kept[round(k * last / (_SHEET_MAX_FRAMES - 1))]
            for k in range(_SHEET_MAX_FRAMES)
        ]
    wanted = {sample[0] for sample in kept}
    sequence = itertools.islice(ImageSequence.Iterator(image), kept[-1][0] + 1)
    frames = [_flatten(frame) for i, frame in enumerate(sequence) if i in wanted]
    if len(frames) < 2:
        return None
    times = tuple(sample[1] / 1000 for sample in kept[: len(frames)])
    return PreparedImage(
        content=_tile(frames, times),
        times=times,
        duration=duration / 1000,
    )


def prepare_image(data: bytes) -> PreparedImage | None:
    """按模型的格式与尺寸要求规整图片（动图转为抽帧拼图），认不出格式时返回 None"""
    try:
        with PILImage.open(BytesIO(data)) as image:
            is_animated = bool(getattr(image, "is_animated", False))
            if is_animated and (sheet := _frame_sheet(image)) is not None:
                return sheet

            media_type = MEDIA_TYPES.get(image.format or "")
            if (
                not is_animated
                and media_type
                and max(image.size) <= MAX_EDGE
                and len(data) <= MAX_BYTES
            ):
                return PreparedImage(
                    content=BinaryContent(data=data, media_type=media_type)
                )

            frame = _flatten(image)
            frame.thumbnail((MAX_EDGE, MAX_EDGE), PILImage.Resampling.LANCZOS)

            buffer = BytesIO()
            frame.save(buffer, format="JPEG", quality=85)
    except Exception as e:
        logger.opt(exception=e).warning("图片解析失败，已跳过")
        return None

    return PreparedImage(
        content=BinaryContent(data=buffer.getvalue(), media_type="image/jpeg")
    )


def normalize_image(data: bytes) -> BinaryContent | None:
    """按模型的格式与尺寸要求规整图片，认不出格式时返回 None"""
    prepared = prepare_image(data)
    return prepared.content if prepared is not None else None


async def _fetch_discord_attachment(bot: DiscordBot, image: Image) -> bytes | None:
    """Discord 附件：按接收时消息段里的 url/proxy_url 下载"""
    if not isinstance(origin := image.origin, DiscordSegment):
        return None
    if origin.type != "attachment":
        return None
    fetched = await bot.fetch_attachments(origin, on_error="skip")
    file = fetched[0].data.get("file") if fetched else None
    return file.content if file is not None else None


def _resolve_bot(bot: Bot | None) -> Bot | None:
    if bot is not None:
        return bot
    try:
        return current_bot.get()
    except LookupError:
        return None


def _resolve_event(event: Event | None) -> Event | None:
    if event is not None:
        return event
    try:
        return current_event.get()
    except LookupError:
        return None


async def fetch_image(
    image: Image, *, bot: Bot | None = None, event: Event | None = None
) -> bytes | None:
    """取出一张图片的原始字节，取不到时返回 None"""
    if image.raw:
        return image.raw_bytes

    resolved_bot = _resolve_bot(bot)
    resolved_event = _resolve_event(event)

    if isinstance(resolved_bot, DiscordBot):
        try:
            if data := await _fetch_discord_attachment(resolved_bot, image):
                return data
        except Exception as e:
            logger.opt(exception=e).warning("Discord 附件下载失败")

    if resolved_bot is not None and resolved_event is not None:
        try:
            if data := await image_fetch(resolved_event, resolved_bot, {}, image):
                return data
        except Exception as e:
            logger.opt(exception=e).debug("适配器取图失败，改为直连下载")

    if not image.url:
        return None
    try:
        return await download_image(image.url)
    except Exception as e:
        logger.opt(exception=e).warning(f"图片下载失败：{image.url}")
        return None


async def prepare_model_images(
    images: Sequence[Image],
    *,
    limit: int | None = None,
    bot: Bot | None = None,
    event: Event | None = None,
) -> list[PreparedImage]:
    """消息里的图片 -> 规整后的模型输入（含动图拼图说明）；取不到或认不出的直接丢掉"""
    selected = images if limit is None else images[:limit]
    payloads = await asyncio.gather(
        *(fetch_image(image, bot=bot, event=event) for image in selected)
    )
    # 缩放、动图抽帧与转码是纯 CPU 活，扔线程里别卡住事件循环
    prepared = await asyncio.gather(
        *(run_sync(prepare_image)(data) for data in payloads if data)
    )
    return [item for item in prepared if item is not None]


async def as_model_inputs(
    images: Sequence[Image], *, limit: int | None = None
) -> list[BinaryContent]:
    """消息里的图片 -> 模型输入；取不到或认不出的图片直接丢掉

    单张图失败不该拖垮整次提问，因此这里只记日志，由调用方按数量差异决定是否提示。
    """
    return [item.content for item in await prepare_model_images(images, limit=limit)]
