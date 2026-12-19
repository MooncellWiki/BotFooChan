"""群聊历史图片的轻量临时磁盘缓存。

官方 QQ 图床链接带短时效 rkey（实测约 1 小时即 400 失效）且没有刷新接口，
飞书的 image_key 离开原事件上下文也不便再拉、Discord 附件签名同样会过期。
这里在收到含图消息后，后台低并发异步拉取、规整（含动图抽帧拼图）并按 sha256
内容寻址落盘：

- 内存里只留轻量索引（文件名、媒体类型、动图说明），不常驻图片字节，适配小内存机器；
- 相同图片/表情包跨群复发自动去重；
- 超过容量上限或保留期后按最近访问时间（mtime LRU）自动淘汰；
- 模型调用 ``view_image`` 或补捞被引用图片时，若后台仍在下载则原地等待，不会重复拉取。
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import time

from nonebot import logger, require
from nonebot.adapters import Bot, Event
from nonebot.utils import run_sync
from nonebot_plugin_alconna.uniseg import Image
from pydantic_ai import BinaryContent

require("nonebot_plugin_localstore")
import nonebot_plugin_localstore as store

from src.providers.llm.media import (
    MEDIA_TYPE_TO_EXT,
    PreparedImage,
    fetch_image,
    prepare_image,
)

from .config import history_config

_EXT_TO_MEDIA_TYPE = {ext: media_type for media_type, ext in MEDIA_TYPE_TO_EXT.items()}
_MAX_FILE_AGE_SECONDS = 7 * 24 * 60 * 60
_PRUNE_EVERY_WRITES = 10
_DEFAULT_CONCURRENCY = 4
_DEFAULT_WAIT_TIMEOUT = 20.0


@dataclass
class MessageImage:
    """一条群聊消息里的单张图片元数据（按需读盘或回退实时拉取）"""

    index: int
    """在所属消息中的序号（从 1 开始）"""
    segment: Image
    """原始 uniseg Image 消息段（用于后台缓存及未命中缓存时的兜底拉取）"""
    cache_key: str = ""
    """落盘后的缓存文件名（sha256 + 扩展名）；未缓存或失败时为空"""
    media_type: str = ""
    """缓存文件的媒体类型（image/jpeg、image/png、image/webp 等）"""
    note: str = ""
    """动图抽帧拼图说明；静图为空"""
    _ready: asyncio.Event | None = field(default=None, repr=False, compare=False)


class ImageCache:
    """群聊历史图片临时磁盘缓存（按 sha256 去重 + LRU 容量裁剪）"""

    def __init__(
        self,
        *,
        cache_dir: Path | None = None,
        max_concurrency: int = _DEFAULT_CONCURRENCY,
    ) -> None:
        self._explicit_dir = cache_dir
        self._resolved_dir: Path | None = None
        self._sem = asyncio.Semaphore(max_concurrency)
        self._tasks: set[asyncio.Task[None]] = set()
        self._writes_since_prune = 0

    def _dir(self) -> Path | None:
        if self._explicit_dir is not None:
            return self._explicit_dir
        if self._resolved_dir is not None:
            return self._resolved_dir
        try:
            self._resolved_dir = store.get_plugin_cache_dir() / "images"
        except Exception:
            return None
        return self._resolved_dir

    def schedule(
        self,
        images: Sequence[MessageImage],
        *,
        bot: Bot | None = None,
        event: Event | None = None,
    ) -> None:
        """收到含图消息后发起后台异步缓存（不阻塞消息主流程）"""
        if not history_config.cache_images or not images:
            return
        for img in images:
            if img.cache_key or img._ready is not None:
                continue
            img._ready = asyncio.Event()
            task = asyncio.create_task(self._cache_one(img, bot=bot, event=event))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _cache_one(
        self,
        img: MessageImage,
        *,
        bot: Bot | None = None,
        event: Event | None = None,
    ) -> None:
        try:
            async with self._sem:
                raw = await fetch_image(img.segment, bot=bot, event=event)
                if not raw:
                    return
                prepared = await run_sync(prepare_image)(raw)
                if prepared is None:
                    return
                await run_sync(self._store_prepared)(img, prepared)
                if img.cache_key and img.segment.raw is not None:
                    # 字节已落盘，释放内存里的原始字节避免长期驻留
                    img.segment.raw = None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.opt(exception=e).debug("后台缓存群聊图片失败")
        finally:
            if img._ready is not None:
                img._ready.set()

    def _store_prepared(self, img: MessageImage, prepared: PreparedImage) -> None:
        cache_dir = self._dir()
        if cache_dir is None:
            return
        cache_dir.mkdir(parents=True, exist_ok=True)
        data = prepared.content.data
        media_type = prepared.content.media_type
        ext = MEDIA_TYPE_TO_EXT.get(media_type, ".jpg")
        digest = hashlib.sha256(data).hexdigest()
        filename = f"{digest}{ext}"
        target = cache_dir / filename

        if target.exists():
            try:
                os.utime(target, None)
            except OSError:
                pass
        else:
            tmp = cache_dir / f".{filename}.{id(img)}.{time.monotonic_ns()}.tmp"
            try:
                tmp.write_bytes(data)
                tmp.replace(target)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise

        img.cache_key = filename
        img.media_type = media_type
        img.note = prepared.note

        self._writes_since_prune += 1
        if self._writes_since_prune >= _PRUNE_EVERY_WRITES:
            self._writes_since_prune = 0
            self.prune()

    def _read_cached(self, img: MessageImage) -> PreparedImage | None:
        if not img.cache_key:
            return None
        cache_dir = self._dir()
        if cache_dir is None:
            return None
        path = cache_dir / img.cache_key
        if not path.is_file():
            return None
        try:
            data = path.read_bytes()
        except OSError:
            return None
        try:
            os.utime(path, None)
        except OSError:
            pass
        media_type = img.media_type or _EXT_TO_MEDIA_TYPE.get(
            path.suffix.lower(), "image/jpeg"
        )
        return PreparedImage(
            content=BinaryContent(data=data, media_type=media_type),
            custom_note=img.note,
        )

    def prune(self) -> int:
        """清理过期与超出容量上限的缓存文件（按 mtime LRU），返回删除数量"""
        cache_dir = self._dir()
        if cache_dir is None or not cache_dir.is_dir():
            return 0

        now = time.time()
        max_bytes = history_config.image_cache_max_mb * 1024 * 1024
        target_bytes = int(max_bytes * 0.85)
        deleted = 0
        entries: list[tuple[float, int, Path]] = []
        total_size = 0

        try:
            with os.scandir(cache_dir) as it:
                for entry in it:
                    if not entry.is_file():
                        continue
                    try:
                        stat = entry.stat()
                    except OSError:
                        continue
                    # 顺手清理上次异常退出遗留的旧临时文件
                    if entry.name.startswith(".") and entry.name.endswith(".tmp"):
                        if now - stat.st_mtime > 300:
                            Path(entry.path).unlink(missing_ok=True)
                        continue
                    if now - stat.st_mtime > _MAX_FILE_AGE_SECONDS:
                        Path(entry.path).unlink(missing_ok=True)
                        deleted += 1
                        continue
                    entries.append((stat.st_mtime, stat.st_size, Path(entry.path)))
                    total_size += stat.st_size
        except OSError as e:
            logger.opt(exception=e).debug("扫描图片缓存目录失败")
            return deleted

        if total_size > max_bytes:
            entries.sort(key=lambda item: item[0])
            for _, size, path in entries:
                if total_size <= target_bytes:
                    break
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    continue
                total_size -= size
                deleted += 1

        return deleted

    async def load(
        self,
        img: MessageImage,
        *,
        wait_timeout: float = _DEFAULT_WAIT_TIMEOUT,
    ) -> PreparedImage | None:
        """加载一张历史图片：优先等后台缓存落盘再读盘，未命中时兜底实时拉取"""
        if img._ready is not None and not img._ready.is_set():
            try:
                await asyncio.wait_for(img._ready.wait(), timeout=wait_timeout)
            except TimeoutError:
                logger.debug("等待后台图片缓存超时，改为直接拉取")

        if (cached := await run_sync(self._read_cached)(img)) is not None:
            return cached

        raw = await fetch_image(img.segment)
        if not raw:
            return None
        prepared = await run_sync(prepare_image)(raw)
        if prepared is None:
            return None

        if history_config.cache_images:
            try:
                await run_sync(self._store_prepared)(img, prepared)
            except Exception as e:
                logger.opt(exception=e).debug("补写历史图片缓存失败")
        return prepared

    async def shutdown(self) -> None:
        """停机时取消仍在进行的后台缓存任务"""
        if not self._tasks:
            return
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


image_cache = ImageCache()
