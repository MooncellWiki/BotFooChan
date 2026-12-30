"""视频转循环 GIF 与动图关键帧抽样。

X 的 GIF 源为 mp4，直接发给聊天平台会变成视频或无法自动播放；同时在容器内存受限
场景下对输入分辨率、帧数、时长与输出尺寸/体积施加上限，防止大图长视频触发 OOM。
"""

import io
from typing import cast

import av
from av.error import BlockingIOError as NotYet
from av.error import EOFError as Drained
import av.filter
from PIL import Image

from .models import MediaTooLarge

_MAX_INPUT_PIXELS = 2_500_000  # 约 1080p 上限，拒绝超高分辨率视频撑爆内存
_MAX_INPUT_FRAMES = 450
_MAX_HEIGHT = 480
# 逐档降低宽高、帧率与时长，尽量在 max_bytes 内保留动图
_PROFILES: tuple[tuple[int, int, int], ...] = (
    (420, 12, 12),
    (320, 10, 10),
    (240, 8, 8),
)
MAX_BYTES = 8 * 1024 * 1024
_SHEET_FRAMES = 4
_SHEET_TILE = 360


def from_video(data: bytes, max_bytes: int = MAX_BYTES) -> bytes:
    """将 mp4 转为无限循环 GIF；超限时逐档压缩，仍超出 ``max_bytes`` 抛出异常。

    纯 CPU/内存密集操作，请通过 ``asyncio.to_thread`` 在线程中调用并限制并发。
    """
    gif = b""
    for width, fps, max_seconds in _PROFILES:
        gif = _encode(data, width=width, fps=fps, max_seconds=max_seconds)
        if len(gif) <= max_bytes:
            return gif
    raise MediaTooLarge(f"动图转码后仍超过体积上限（{len(gif)} > {max_bytes} 字节）")


def sample_frames_sheet(data: bytes) -> bytes | None:
    """从 mp4 均匀抽取至多 4 帧拼成 2×2 JPEG 缩略图，供视觉模型审看动图内容。"""
    frames: list[Image.Image] = []
    with av.open(io.BytesIO(data), "r") as source:
        if not source.streams.video:
            return None
        video = source.streams.video[0]
        _check_video_dimensions(video)
        decoded: list[Image.Image] = []
        for idx, frame in enumerate(source.decode(video)):
            if idx >= _MAX_INPUT_FRAMES:
                break
            if frame.time is not None and frame.time >= _PROFILES[0][2]:
                break
            if idx % 3 == 0:
                img = frame.to_image().convert("RGB")
                img.thumbnail((_SHEET_TILE, _SHEET_TILE), Image.Resampling.BILINEAR)
                decoded.append(img)
                if len(decoded) >= 36:
                    break
        if not decoded:
            return None
        if len(decoded) <= _SHEET_FRAMES:
            frames = decoded
        else:
            last = len(decoded) - 1
            frames = [
                decoded[round(i * last / (_SHEET_FRAMES - 1))]
                for i in range(_SHEET_FRAMES)
            ]
    cols = 1 if len(frames) == 1 else 2
    rows = (len(frames) + cols - 1) // cols
    cw = max(img.width for img in frames)
    ch = max(img.height for img in frames)
    gap = 4
    sheet = Image.new(
        "RGB",
        (cols * cw + (cols - 1) * gap, rows * ch + (rows - 1) * gap),
        (40, 40, 40),
    )
    for idx, img in enumerate(frames):
        x = (idx % cols) * (cw + gap) + (cw - img.width) // 2
        y = (idx // cols) * (ch + gap) + (ch - img.height) // 2
        sheet.paste(img, (x, y))
    out = io.BytesIO()
    sheet.save(out, "JPEG", quality=82)
    return out.getvalue()


def _check_video_dimensions(video: av.VideoStream) -> None:
    width = video.codec_context.width or 0
    height = video.codec_context.height or 0
    if width <= 0 or height <= 0:
        return
    if width * height > _MAX_INPUT_PIXELS:
        raise MediaTooLarge(f"视频分辨率过高（{width}x{height}），已跳过动图转换")


def _encode(data: bytes, *, width: int, fps: int, max_seconds: int) -> bytes:
    out = io.BytesIO()
    with (
        av.open(io.BytesIO(data), "r") as source,
        av.open(out, "w", format="gif", options={"loop": "0"}) as target,
    ):
        if not source.streams.video:
            raise ValueError("no video in the file")
        video = source.streams.video[0]
        _check_video_dimensions(video)
        graph = av.filter.Graph()
        entry = graph.add_buffer(template=video)
        fps_node = graph.add("fps", str(fps))
        scale = graph.add(
            "scale",
            f"w=min({width}\\,iw):h=min({_MAX_HEIGHT}\\,ih)"
            ":force_original_aspect_ratio=decrease:flags=lanczos",
        )
        split = graph.add("split")
        palette = graph.add("palettegen", "stats_mode=diff")
        use = graph.add("paletteuse", "dither=bayer:bayer_scale=4:diff_mode=rectangle")
        end = graph.add("buffersink")
        entry.link_to(fps_node)
        fps_node.link_to(scale)
        scale.link_to(split)
        split.link_to(use, 0, 0)
        split.link_to(palette, 1, 0)
        palette.link_to(use, 0, 1)
        use.link_to(end)
        graph.configure()
        for idx, frame in enumerate(source.decode(video)):
            if idx >= _MAX_INPUT_FRAMES:
                break
            if frame.time is not None and frame.time >= max_seconds:
                break
            if frame.width * frame.height > _MAX_INPUT_PIXELS:
                raise MediaTooLarge("视频帧尺寸超出上限")
            graph.push(frame)
        graph.push(None)
        stream: av.VideoStream | None = None
        while True:
            try:
                frame = graph.pull()
            except Drained, NotYet:
                break
            assert isinstance(frame, av.VideoFrame)
            if stream is None:
                stream = cast("av.VideoStream", target.add_stream("gif", rate=fps))
                codec = stream.codec_context
                codec.width, codec.height, codec.pix_fmt = (
                    frame.width,
                    frame.height,
                    "pal8",
                )
            target.mux(stream.encode(frame))
        if stream is None:
            raise ValueError("no frames in the video")
        target.mux(stream.encode(None))
    return out.getvalue()
