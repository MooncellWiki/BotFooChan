"""独立触发的链接中文卡片命令（``zskp``，别名 ``kkt`` / ``zcard``）。

把 X、微博、小红书、B 站视频、Reddit、YouTube 的帖子/视频链接抓取、按需翻译并渲染成
双语卡片图片发出；含 X 动图（GIF）时对动图抽帧送审并异步将 mp4 转成循环 GIF 补发，
同时把卡片摘要与完整内容记入 ``chat_history`` 以便群友回复卡片继续追问或聊天。
"""

import asyncio
import json
import re
from typing import Any

from arclet.alconna import AllParam
from nonebot import get_driver, logger
from nonebot.adapters.qq import Bot as QQBot
from nonebot.internal.adapter import Bot, Event
from nonebot_plugin_alconna import Alconna, Args, Match, on_alconna
from nonebot_plugin_alconna.builtins.extensions.reply import ReplyRecordExtension
from nonebot_plugin_alconna.uniseg import (
    Hyper,
    Image,
    MsgId,
    Receipt,
    Reply,
    Text,
    UniMessage,
    message_reaction,
)

from src.providers.chat_history import recorder, scope_id, sent_refs
from src.providers.llm import UsageTracker, resolve_endpoint
from src.providers.platform.mentions import qq_ref_msg_idx
from src.providers.platform.qq_card import extract_qq_card
from src.providers.platform.qq_forward import extract_qq_forward
from src.providers.playwright import plugin_config as playwright_config

from .config import plugin_config as config
from .linkcard import (
    SITE_NAMES,
    CardTarget,
    Content,
    LinkCardError,
    Pictures,
    card_target,
    described,
    gif,
    lay_out,
    load_pictures,
    needs_model,
    read_post,
    render_card_png,
    translate,
)
from .linkcard.ssrf import GIF_MAX_DOWNLOAD, download

# 按源文本出现顺序依次匹配完整 URL 或裸域名路径（如 x.com/u/status/1），
# 避免后出现的带协议头链接抢占更早出现的裸链接
_CANDIDATE_RE = re.compile(
    r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+"
    r"|(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,24}/[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+"
)
_USAGE = (
    "用法：zskp <链接>（别名 kkt / zcard，也支持带 / 前缀），"
    "或回复带链接/分享卡片的消息发 zskp。\n"
    f"目前支持：{'、'.join(SITE_NAMES.values())}。"
)

_inflight: set[tuple[str, str]] = set()
_GIF_SEMAPHORE = asyncio.Semaphore(2)

# priority=2, block=True：排在 chat_history(1) 后、bili_parser(5) 前，
# 确保记录历史不受影响，同时避免 B 站卡片命令触发两份回复
linkcard = on_alconna(
    Alconna(["", "/"], "zskp", Args["content?", AllParam]),
    aliases={"kkt", "zcard"},
    extensions=[ReplyRecordExtension()],
    priority=2,
    block=True,
)


def resolve_card_proxy() -> str | None:
    """链接卡片与 X 适配器代理：优先 ``zssm_card_proxy``，否则回退 ``BROWSER_PROXY``"""
    proxy = (config.zssm_card_proxy or playwright_config.browser_proxy or "").strip()
    return proxy or None


def resolve_watermark_name() -> str:
    """卡片底部署名：优先 ``zssm_card_watermark``，否则取全局 ``NICKNAME``。"""
    if name := config.zssm_card_watermark.strip():
        return name
    try:
        nicknames = get_driver().config.nickname
    except Exception:
        nicknames = set()
    return next(iter(sorted(nicknames)), "BotFooChan")


def _candidates_from_text(text: str) -> list[str]:
    if not text:
        return []
    return [m.group(0) for m in _CANDIDATE_RE.finditer(text)]


def _extract_hrefs_from_json(node: object, out: list[str]) -> None:
    if isinstance(node, dict):
        if isinstance(href := node.get("href"), str) and href.strip():
            out.append(href.strip())
        if isinstance(text := node.get("text"), str) and text.strip():
            out.extend(_candidates_from_text(text))
        for key, value in node.items():
            if key not in ("href", "text"):
                _extract_hrefs_from_json(value, out)
    elif isinstance(node, list):
        for item in node:
            _extract_hrefs_from_json(item, out)


def _candidates_from_uni_message(uni_msg: UniMessage) -> list[str]:
    candidates: list[str] = []
    if (card := extract_qq_card(uni_msg)) is not None:
        if card.jump_url:
            candidates.append(card.jump_url)
        return candidates
    if (forward := extract_qq_forward(uni_msg)) is not None:
        candidates.extend(_candidates_from_text(forward.format_text(compact=False)))
        return candidates
    for seg in uni_msg:
        if isinstance(seg, Text):
            # 飞书等平台的超链接段可能只在 origin.data["href"] 里保留真实地址
            origin: Any = getattr(seg, "origin", None)
            if origin is not None and isinstance(
                origin_data := getattr(origin, "data", None), dict
            ):
                if isinstance(href := origin_data.get("href"), str) and href.strip():
                    candidates.append(href.strip())
            candidates.extend(_candidates_from_text(seg.text))
        elif isinstance(seg, Hyper) and seg.format == "json":
            raw_content = seg.content
            parsed: object = None
            if isinstance(raw_content, str):
                try:
                    parsed = json.loads(raw_content)
                except ValueError:
                    parsed = None
            else:
                parsed = raw_content
            if parsed is not None:
                _extract_hrefs_from_json(parsed, candidates)
    return candidates


def find_card_target(
    content_msg: UniMessage | None,
    reply_msg: UniMessage | None,
    fallback_text: str = "",
) -> CardTarget | None:
    """按「命令参数 → 被回复消息 → 缓冲捞回文本」顺序查找首个可制卡的链接。"""
    candidates: list[str] = []
    if content_msg is not None:
        candidates.extend(_candidates_from_uni_message(content_msg))
    if reply_msg is not None:
        candidates.extend(_candidates_from_uni_message(reply_msg))
    if fallback_text:
        candidates.extend(_candidates_from_text(fallback_text))
    for item in candidates:
        if (target := card_target(item)) is not None:
            return target
    return None


def _receipt_ids(receipt: Receipt) -> list[str]:
    """从发送回执提取可用于引用匹配的消息 id / ref_idx（官 Q 优先 ref_idx）。"""
    ids: list[str] = []
    for raw in getattr(receipt, "msg_ids", None) or []:
        if isinstance(raw, dict):
            if isinstance(data := raw.get("data"), dict):
                raw = data
            for key in ("message_id", "id", "msg_id"):
                if (value := raw.get(key)) is not None:
                    val = str(value)
                    if val and val not in ids:
                        ids.append(val)
                    break
        elif raw is not None:
            if ref_idx := getattr(getattr(raw, "ext_info", None), "ref_idx", None):
                val = str(ref_idx)
                if val and val not in ids:
                    ids.append(val)
            if msg_id := getattr(raw, "id", None):
                val = str(msg_id)
                if val and val not in ids:
                    ids.append(val)
            elif not ids:
                val = str(raw)
                if val:
                    ids.append(val)
    return ids


async def _react(emoji: str, msg_id: str, event: Event, bot: Bot) -> None:
    # 424 / 144 是 QQ 专属数字表情 ID，飞书和 Discord 不认，避免无意义的报错调用
    if not isinstance(bot, QQBot):
        return
    try:
        await message_reaction(emoji, msg_id, event, bot)
    except Exception as exc:
        logger.opt(exception=exc).debug("发送消息表情回应失败")


async def _preload_gif_videos(
    content: Content,
    pictures: Pictures,
    *,
    proxy: str | None = None,
) -> tuple[dict[str, bytes], dict[int, list[bytes]]]:
    """预下载主帖与引用帖的 GIF mp4 并抽帧供视觉模型审看。

    返回 ``(url -> mp4, 帖子编号 -> 抽帧图列表)``。
    """
    targets: list[tuple[int, str]] = []
    for number, (entry, covers) in enumerate(
        zip(content.entries(), pictures.photos, strict=True), 1
    ):
        if entry is not content.main and entry is not content.main.quote:
            continue
        for media, cover in zip(entry.photos, covers, strict=True):
            if media.video and cover:
                targets.append((number, media.video))
    if not targets:
        return {}, {}

    async def _fetch_one(url: str) -> tuple[bytes | None, bytes | None]:
        try:
            video = await download(url, GIF_MAX_DOWNLOAD, proxy=proxy)
            sheet = await asyncio.to_thread(gif.sample_frames_sheet, video)
            return video, sheet
        except Exception as exc:
            logger.warning(f"card gif preload {url} failed: {exc!r}")
            return None, None

    results = await asyncio.gather(*(_fetch_one(url) for _, url in targets))
    videos: dict[str, bytes] = {}
    sheets: dict[int, list[bytes]] = {}
    for (number, url), (video, sheet) in zip(targets, results, strict=True):
        if video is not None and sheet is not None:
            videos[url] = video
            sheets.setdefault(number, []).append(sheet)
    return videos, sheets


async def _build_gifs(
    content: Content,
    pictures: Pictures,
    preloaded: dict[str, bytes],
) -> list[bytes]:
    """将已审看、未被拦截且封面已加载的动图 mp4 转为循环 GIF（受并发与体积上限约束）"""
    items: list[tuple[str, bytes]] = []
    for entry, covers in zip(content.entries(), pictures.photos, strict=True):
        if (
            (entry is content.main or entry is content.main.quote)
            and not entry.withheld
            and not entry.photos_unreviewed
        ):
            for media, cover in zip(entry.photos, covers, strict=True):
                if media.video and cover and (raw := preloaded.get(media.video)):
                    items.append((media.video, raw))
    if not items:
        return []
    budget = gif.MAX_BYTES // len(items)
    made = await asyncio.gather(*(_convert_gif(url, raw, budget) for url, raw in items))
    return [item for item in made if item is not None]


async def _convert_gif(url: str, video: bytes, max_bytes: int) -> bytes | None:
    try:
        async with _GIF_SEMAPHORE:
            return await asyncio.to_thread(gif.from_video, video, max_bytes)
    except Exception as exc:
        logger.warning(f"card gif {url} failed: {exc!r}")
        return None


@linkcard.handle()
async def handle_linkcard(
    msg_id: MsgId,
    ext: ReplyRecordExtension,
    event: Event,
    bot: Bot,
    content: Match[UniMessage],
):
    msg = event.get_message()
    scope = scope_id(event)
    tracker = UsageTracker()

    reply = ext.get_reply(msg_id)
    reply_msg: UniMessage | None = None
    fallback_text = ""
    if reply is not None:
        # 不论适配器是否带回 reply.msg（如 Discord 仅带 reply.id），先查会话缓冲兜底
        if (reply_rec := recorder.find(scope, str(reply.id))) is not None:
            fallback_text = reply_rec.detail or reply_rec.text
        if reply.msg:
            raw = reply.msg
            if isinstance(raw, str):
                raw = msg.__class__(raw)
            reply_msg = UniMessage.generate_sync(message=raw)  # pyright: ignore[reportAttributeAccessIssue]
    elif ref_idx := qq_ref_msg_idx(event):
        if (fallback_rec := recorder.find(scope, ref_idx)) is not None:
            fallback_text = fallback_rec.detail or fallback_rec.text

    target = find_card_target(
        content.result if content.available else None,
        reply_msg,
        fallback_text=fallback_text,
    )
    if target is None:
        return await UniMessage(Text(_USAGE)).send(reply_to=Reply(msg_id))

    inflight_key = (scope, target.key)
    if inflight_key in _inflight:
        return await UniMessage(Text("正在生成这张卡片，请稍等")).send(
            reply_to=Reply(msg_id)
        )

    _inflight.add(inflight_key)
    gif_task: asyncio.Task[list[bytes]] | None = None
    try:
        await _react("424", msg_id, event, bot)
        proxy = resolve_card_proxy()
        try:
            with tracker.stage("读取帖子"):
                post = await read_post(
                    target.url,
                    proxy=proxy,
                    x_bearer_token=config.zssm_x_bearer_token,
                )
        except LinkCardError as exc:
            return await UniMessage(Text(f"读不到这个链接：{exc}")).send(
                reply_to=Reply(msg_id)
            )

        card_content = lay_out(post)
        with tracker.stage("下载配图"):
            pictures = await load_pictures(card_content, proxy=proxy)

        preloaded_gifs: dict[str, bytes] = {}
        gif_sheets: dict[int, list[bytes]] = {}
        model_required = needs_model(card_content)

        if model_required:
            model_ref = config.zssm_card_model or config.zssm_ai_model
            try:
                endpoint = resolve_endpoint(model_ref) if model_ref else None
            except ValueError as exc:
                return await UniMessage(Text(f"卡片翻译模型配置无效：{exc}")).send(
                    reply_to=Reply(msg_id)
                )
            if endpoint is None:
                return await UniMessage(
                    Text(
                        "卡片翻译还没有配置模型，"
                        "请设置 zssm_card_model 或 zssm_ai_model"
                    )
                ).send(reply_to=Reply(msg_id))

            if endpoint.supports_vision and config.zssm_card_send_gif:
                with tracker.stage("预载动图"):
                    preloaded_gifs, gif_sheets = await _preload_gif_videos(
                        card_content, pictures, proxy=proxy
                    )
            elif not endpoint.supports_vision:
                # 非视觉模型无法审核配图，隐藏需要模型审核的站点图片并跳过 GIF 补发
                for entry in card_content.entries():
                    if entry.photos:
                        entry.photos_unreviewed = True

            seen = {
                n: [b for b in photos if b]
                for n, photos in enumerate(pictures.photos, 1)
            }
            try:
                await translate(
                    endpoint, card_content, seen, tracker, gif_sheets=gif_sheets
                )
            except Exception as exc:
                logger.opt(exception=exc).error(f"链接卡片翻译失败: {target.url}")
                return await UniMessage(Text("卡片翻译失败，请稍后重试")).send(
                    reply_to=Reply(msg_id)
                )
        elif config.zssm_card_send_gif:
            preloaded_gifs, _ = await _preload_gif_videos(
                card_content, pictures, proxy=proxy
            )

        bot_name = resolve_watermark_name()
        try:
            with tracker.stage("渲染卡片"):
                png = await render_card_png(card_content, pictures, bot_name)
        except Exception as exc:
            logger.opt(exception=exc).error(f"链接卡片渲染失败: {target.url}")
            return await UniMessage(Text("卡片渲染失败，请检查渲染服务状态")).send(
                reply_to=Reply(msg_id)
            )

        # 发卡片同时后台转码已审看的 X GIF，重叠上传与编码耗时
        if config.zssm_card_send_gif and preloaded_gifs:
            gif_task = asyncio.create_task(
                _build_gifs(card_content, pictures, preloaded_gifs)
            )

        try:
            receipt = await UniMessage(
                Image(raw=png, mimetype="image/png", name="card.png")
            ).send(reply_to=Reply(msg_id))
        except Exception as exc:
            logger.opt(exception=exc).error(f"链接卡片发送失败: {target.url}")
            return await UniMessage(Text("卡片图片发送失败，请稍后重试")).send(
                reply_to=Reply(msg_id)
            )

        # 写入会话缓冲与已发索引，群友回复卡片追问/聊天时 bot 能读懂卡片文字
        r_ids = _receipt_ids(receipt)
        primary_id = r_ids[0] if r_ids else ""
        alt_id = r_ids[1] if len(r_ids) > 1 else ""
        desc = described(card_content)
        recorder.record_self(
            scope,
            bot_name,
            desc["summary"],
            bot.self_id,
            message_id=primary_id,
            ref_id=alt_id,
            detail=desc["text"],
        )
        if r_ids:
            sent_refs.record(bot.self_id, *r_ids)

        if gif_task is not None and (moving := await gif_task):
            try:
                if isinstance(bot, QQBot):
                    # 官 Q 单条富媒体消息只允许附带一张媒体，逐张发出
                    for idx, item in enumerate(moving, 1):
                        await UniMessage(
                            Image(
                                raw=item,
                                mimetype="image/gif",
                                name=f"card_{idx}.gif",
                            )
                        ).send()
                else:
                    await UniMessage(
                        [
                            Image(
                                raw=item,
                                mimetype="image/gif",
                                name=f"card_{idx}.gif",
                            )
                            for idx, item in enumerate(moving, 1)
                        ]
                    ).send()
            except Exception as exc:
                logger.warning(f"sending gifs of {target.url} failed: {exc!r}")

        await _react("144", msg_id, event, bot)
    finally:
        if gif_task is not None and not gif_task.done():
            gif_task.cancel()
            await asyncio.gather(gif_task, return_exceptions=True)
        _inflight.discard(inflight_key)
