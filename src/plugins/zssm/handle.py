import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from arclet.alconna import AllParam
import httpx
from nonebot import logger
from nonebot.internal.adapter import Bot, Event
from nonebot_plugin_alconna import Alconna, Args, Match, on_alconna
from nonebot_plugin_alconna.builtins.extensions.reply import ReplyRecordExtension
from nonebot_plugin_alconna.builtins.uniseg.market_face import MarketFace
from nonebot_plugin_alconna.uniseg import (
    At,
    AtAll,
    Emoji,
    Image,
    MsgId,
    Reference,
    Reply,
    Text,
    UniMessage,
    message_reaction,
)
from pydantic_ai.messages import UserContent

from src.providers.chat_history import (
    HistoryWindow,
    MessageImage,
    Record,
    image_cache,
    recorder,
    scope_id,
)
from src.providers.llm import UsageTracker, resolve_endpoint
from src.providers.llm.media import PreparedImage, prepare_image, prepare_model_images
from src.providers.platform.mentions import qq_ref_msg_idx
from src.providers.platform.qq_card import extract_qq_card
from src.providers.platform.qq_forward import (
    MAX_FORWARD_IMAGES,
    QQForwardAttachment,
    extract_qq_forward,
    is_qq_forward_header,
    qq_media_fileid,
)

from .card_handle import resolve_card_proxy
from .config import plugin_config as config
from .linkcard import LinkCardError, PostGone
from .linkcard.sites import x as x_site
from .linkcard.ssrf import IMAGE_MAX_DOWNLOAD
from .linkcard.ssrf import download as guarded_download
from .processors.ai import generate_ai_response
from .processors.pdf import process_pdf
from .processors.web import process_web_page
from .reply import send_answer

# 从文件加载系统提示词
SYSTEM_PROMPT_RAW = (
    Path(__file__).parent.joinpath("prompt.txt").read_text(encoding="utf-8")
)
SEARCH_PROMPT = """
## 联网搜索
- 你可以联网搜索
- 遇到不认识的新词、网络梗、近期事件或拿不准的事实，先搜索再解释，不要凭印象编造
- 搜索只是帮你弄懂内容，最终仍然只按约定输出一个 json 对象
- 今天是 {today:%Y-%m-%d}"""
"""开启联网搜索时追加在系统提示词之后；不给日期的话模型连「近期」指什么都不知道"""
TZ = ZoneInfo("Asia/Shanghai")

_URL_RE = re.compile(r"\b(?:https?):\/\/[^\s\/?#]+[^\s]*\b")
_PDF_RE = re.compile(r"\b(?:https?):\/\/[^\s\/?#]+[^\s]*\.pdf\b", re.IGNORECASE)
_MAX_IMAGES = 2
_MAX_FORWARD_IMAGES = 4
_MAX_X_IMAGES = 4
_CARD_PREVIEW_TOKEN = "\x00CARD_PREVIEW\x00"

zssm = on_alconna(
    Alconna("zssm", Args["content?", AllParam]), extensions=[ReplyRecordExtension()]
)


@dataclass
class _ExtractedMessage:
    display: str
    urls: list[str]
    card_preview_url: str = ""
    forward_images: list[tuple[str, QQForwardAttachment]] = field(default_factory=list)
    has_non_url_text: bool = False
    unsupported_reason: str | None = None


def _extract_uni_message(
    uni_msg: UniMessage,
    image_list: list[Image],
    *,
    allow_unsupported: bool = False,
    token_prefix: str = "FWD",
) -> _ExtractedMessage:
    """把消息拆成展示文本、可抓取网页链接与图片。

    QQ 官方结构化卡片（``[卡片消息]``）与合并转发（``[...聊天记录]``）会单独解析：
    剥离图片/视频等 CDN 链接，避免把图床 URL 丢进 Playwright，并把内层图片作为可选
    视觉素材交给模型看。
    """
    if (card := extract_qq_card(uni_msg)) is not None:
        extras: list[str] = []
        for item in uni_msg:
            if isinstance(item, Text):
                continue
            if isinstance(item, Image):
                image_list.append(item)
                extras.append(f"[图片 {len(image_list)}]")
            elif not allow_unsupported and isinstance(item, Reference):
                return _ExtractedMessage("", [], unsupported_reason="不支持引用消息")
            elif not allow_unsupported and isinstance(item, MarketFace):
                return _ExtractedMessage("", [], unsupported_reason="不支持商城表情")
            else:
                extras.append(str(item))
        placeholder = _CARD_PREVIEW_TOKEN if card.preview_url else ""
        card_text = card.format_text(preview_placeholder=placeholder)
        display = f"{''.join(extras)}\n{card_text}" if extras else card_text
        urls = [card.jump_url] if card.jump_url else []
        has_non_url_text = bool(
            card.title or card.desc or card.prompt or card.source or card.extra
        )
        return _ExtractedMessage(
            display=display,
            urls=urls,
            card_preview_url=card.preview_url,
            has_non_url_text=has_non_url_text,
        )

    if (forward := extract_qq_forward(uni_msg)) is not None:
        extras = []
        for item in uni_msg:
            if isinstance(item, Text | Emoji | At | AtAll | Reply):
                continue
            if isinstance(item, Image):
                image_list.append(item)
                extras.append(f"[图片 {len(image_list)}]")
            elif not allow_unsupported and isinstance(item, Reference):
                return _ExtractedMessage("", [], unsupported_reason="不支持引用消息")
            elif not allow_unsupported and isinstance(item, MarketFace):
                return _ExtractedMessage("", [], unsupported_reason="不支持商城表情")
            else:
                extras.append(str(item))

        forward_images: list[tuple[str, QQForwardAttachment]] = []

        def make_token(index: int, att: QQForwardAttachment) -> str:
            token = f"\x00{token_prefix}_IMG_{index}\x00"
            forward_images.append((token, att))
            return token

        forward_text = forward.format_text(
            compact=False,
            max_images=MAX_FORWARD_IMAGES,
            image_placeholder=make_token,
        )
        display = f"{''.join(extras)}\n{forward_text}" if extras else forward_text
        urls = _URL_RE.findall(display)
        non_url_text = _URL_RE.sub("", display)
        for token, _ in forward_images:
            non_url_text = non_url_text.replace(token, "")
        return _ExtractedMessage(
            display=display,
            urls=urls,
            forward_images=forward_images,
            has_non_url_text=bool(non_url_text.strip()),
        )

    display = ""
    for item in uni_msg:
        if isinstance(item, Image):
            # 图片按出现顺序编号，与随消息附上的图片一一对应
            image_list.append(item)
            display += f"[图片 {len(image_list)}]"
        elif not allow_unsupported and isinstance(item, Reference):
            return _ExtractedMessage("", [], unsupported_reason="不支持引用消息")
        elif not allow_unsupported and isinstance(item, MarketFace):
            return _ExtractedMessage("", [], unsupported_reason="不支持商城表情")
        else:
            display += str(item)

    urls = _URL_RE.findall(display)
    non_url_text = _URL_RE.sub("", display).strip()
    return _ExtractedMessage(
        display=display,
        urls=urls,
        has_non_url_text=bool(non_url_text),
    )


def _strip_preview_token(text: str, replacement: str = "") -> str:
    if replacement:
        text = text.replace(_CARD_PREVIEW_TOKEN, replacement, 1)
    return text.replace(f"\n{_CARD_PREVIEW_TOKEN}", "").replace(_CARD_PREVIEW_TOKEN, "")


async def _load_optional_image(
    url: str,
    cached: tuple[MessageImage, ...] = (),
) -> PreparedImage | None:
    """加载卡片封面图或图片直链：优先复用聊天记录缓存，失败返回 None 不阻断主流程。"""
    for item in cached:
        if item.segment.url == url or len(cached) == 1:
            if (prepared := await image_cache.load(item)) is not None:
                return prepared
    prepared_list = await prepare_model_images([Image(url=url)])
    return prepared_list[0] if prepared_list else None


async def _load_x_media_image(
    url: str, *, proxy: str | None = None
) -> PreparedImage | None:
    """通过 SSRF 防护客户端下载 X 帖子附图并规整为模型输入，失败返回 None。"""
    if not url:
        return None
    try:
        raw = await guarded_download(
            url, IMAGE_MAX_DOWNLOAD, referer="https://x.com/", proxy=proxy
        )
    except Exception as exc:
        logger.warning(f"下载 X 帖子附图失败 {url}: {exc!r}")
        return None
    return await asyncio.to_thread(prepare_image, raw)


async def _load_forward_image(
    att: QQForwardAttachment,
    index: int,
    cached: tuple[MessageImage, ...] = (),
) -> PreparedImage | None:
    """加载合并转发里的单张图片：优先按 URL / fileid / 位置复用磁盘缓存。"""
    target_fileid = qq_media_fileid(att.url)
    candidate: MessageImage | None = None
    for item in cached:
        cached_url = item.segment.url or ""
        if cached_url == att.url or (
            target_fileid and qq_media_fileid(cached_url) == target_fileid
        ):
            candidate = item
            break
    if candidate is None and 0 <= index < len(cached):
        candidate = cached[index]
    if candidate is not None:
        if (prepared := await image_cache.load(candidate)) is not None:
            return prepared
    prepared_list = await prepare_model_images([Image(url=att.url)])
    return prepared_list[0] if prepared_list else None


async def _react(emoji: str, msg_id: str, event: Event, bot: Bot) -> None:
    """用表情回应标记处理进度。

    这几个是 QQ 的表情 id，飞书、Discord 不认，发不出去也不该打断解释本身。
    """
    try:
        await message_reaction(emoji, msg_id, event, bot)
    except Exception as e:
        logger.opt(exception=e).debug("发送消息表情回应失败")


@zssm.handle()
async def handle(
    msg_id: MsgId,
    ext: ReplyRecordExtension,
    event: Event,
    bot: Bot,
    content: Match[UniMessage],
):
    """处理zssm命令

    Args:
        msg_id: 消息ID
        ext: 回复记录扩展
        event: 事件对象
        bot: 机器人对象
        content: 消息内容
    """
    msg = event.get_message()
    scope = scope_id(event)
    tracker = UsageTracker()
    system_prompt = SYSTEM_PROMPT_RAW
    if config.zssm_ai_web_search:
        system_prompt += SEARCH_PROMPT.format(today=datetime.now(TZ))
    user_prompt = ""
    image_list: list[Image] = []
    cached_reply_images: tuple[MessageImage, ...] = ()
    card_preview_url = ""
    forward_images: list[tuple[str, QQForwardAttachment, bool]] = []
    msg_urls: list[str] = []
    has_non_url_text = False

    # 处理回复消息；官 Q 偶发不下发 msg_elements 时从会话缓冲按 ref_msg_idx 捞回
    reply = ext.get_reply(msg_id)
    fallback_record: Record | None = None
    reply_record: Record | None = None
    if reply is not None:
        reply_record = recorder.find(scope, str(reply.id))
    elif ref_idx := qq_ref_msg_idx(event):
        fallback_record = recorder.find(scope, ref_idx)

    if reply:
        if reply_record is not None and reply_record.detail:
            # 引用的是机器人发出的链接卡片，直接展开其记录的原文/译文（不重抓原链）
            user_prompt += f"<type: text>\n{reply_record.detail}\n</type: text>"
            has_non_url_text = True
        elif not reply.msg:
            # Discord 等适配器偶发只下发 Reply(id=...)，优先从会话缓冲捞回原消息
            if reply_record is not None:
                fallback_record = reply_record
                fallback_text = reply_record.text
                cached_reply_images = reply_record.images
                if cached_reply_images and not fallback_text:
                    fallback_text = " ".join(
                        f"[图片 {i}]" for i in range(1, len(cached_reply_images) + 1)
                    )
                user_prompt += f"<type: text>\n{fallback_text}\n</type: text>"
                msg_urls.extend(_URL_RE.findall(fallback_text))
                if _URL_RE.sub("", fallback_text).strip():
                    has_non_url_text = True
            else:
                return await UniMessage(Text("上一条消息内容为空")).send(
                    reply_to=Reply(msg_id)
                )
        else:
            reply_msg_raw = reply.msg
            if isinstance(reply_msg_raw, str):
                reply_msg_raw = msg.__class__(reply_msg_raw)

            reply_msg = UniMessage.generate_sync(message=reply_msg_raw)  # pyright: ignore[reportAttributeAccessIssue]
            extracted = _extract_uni_message(
                reply_msg, image_list, token_prefix="REPLY_FWD"
            )
            if extracted.unsupported_reason:
                return await UniMessage(Text(extracted.unsupported_reason)).send(
                    reply_to=Reply(msg_id)
                )
            user_prompt += f"<type: text>\n{extracted.display}\n</type: text>"
            msg_urls.extend(extracted.urls)
            if extracted.card_preview_url:
                card_preview_url = extracted.card_preview_url
            forward_images.extend(
                (token, att, True) for token, att in extracted.forward_images
            )
            has_non_url_text = has_non_url_text or extracted.has_non_url_text
            if reply_record is not None and reply_record.images:
                cached_reply_images = reply_record.images
    elif fallback_record is not None:
        if fallback_record.detail:
            user_prompt += f"<type: text>\n{fallback_record.detail}\n</type: text>"
            has_non_url_text = True
        else:
            fallback_text = fallback_record.text
            cached_reply_images = fallback_record.images
            if cached_reply_images and not fallback_text:
                fallback_text = " ".join(
                    f"[图片 {i}]" for i in range(1, len(cached_reply_images) + 1)
                )
            user_prompt += f"<type: text>\n{fallback_text}\n</type: text>"
            msg_urls.extend(_URL_RE.findall(fallback_text))
            if _URL_RE.sub("", fallback_text).strip():
                has_non_url_text = True

    has_quoted = reply is not None or fallback_record is not None

    # 处理输入内容
    if content.available:
        extracted = _extract_uni_message(
            content.result,
            image_list,
            allow_unsupported=True,
            token_prefix="INPUT_FWD",
        )
        if has_quoted:
            user_prompt += f"<type: interest>\n{extracted.display}\n</type: interest>"
        else:
            user_prompt += f"<type: text>\n{extracted.display}\n</type: text>"
        msg_urls.extend(extracted.urls)
        if not card_preview_url and extracted.card_preview_url:
            card_preview_url = extracted.card_preview_url
        forward_images.extend(
            (token, att, False) for token, att in extracted.forward_images
        )
        has_non_url_text = has_non_url_text or extracted.has_non_url_text

    if not user_prompt and not image_list and not cached_reply_images:
        return await UniMessage(Text("请回复或输入内容")).send(reply_to=Reply(msg_id))

    # 验证API配置
    endpoint = resolve_endpoint(config.zssm_ai_model) if config.zssm_ai_model else None
    if endpoint is None:
        return await UniMessage(Text("未配置 AI 模型, 暂时无法使用")).send(
            reply_to=Reply(msg_id)
        )

    await _react("424", msg_id, event, bot)

    # 处理消息里显式附带的图片, 最多 2 张
    if len(image_list) > _MAX_IMAGES:
        return await UniMessage(Text(f"图片数量超过限制, 最多 {_MAX_IMAGES} 张")).send(
            reply_to=Reply(msg_id)
        )

    # 图片直接交给模型看，不再先让另一个模型转述成文字
    image_inputs: list[UserContent] = []
    attached_images = 0
    if image_list:
        if not endpoint.supports_vision:
            return await UniMessage(
                Text(f"当前模型 {config.zssm_ai_model} 看不了图片")
            ).send(reply_to=Reply(msg_id))
        with tracker.stage("读取图片"):
            prepared_images = await prepare_model_images(image_list)
        # 少一张 [图片 N] 就对不上号了，干脆整体报错
        if len(prepared_images) < len(image_list):
            return await UniMessage(Text("图片获取失败")).send(reply_to=Reply(msg_id))
        for img in prepared_images:
            attached_images += 1
            if img.note:
                image_inputs.append(f"[图片 {attached_images}]{img.note}：")
            image_inputs.append(img.content)
    if fallback_record is not None and cached_reply_images and endpoint.supports_vision:
        fallback_limit = (
            _MAX_FORWARD_IMAGES
            if is_qq_forward_header(fallback_record.text)
            else _MAX_IMAGES
        )
        remaining = fallback_limit - attached_images
        if remaining > 0:
            with tracker.stage("读取图片"):
                for cached_img in cached_reply_images[:remaining]:
                    if (prepared := await image_cache.load(cached_img)) is not None:
                        attached_images += 1
                        if prepared.note:
                            image_inputs.append(
                                f"[图片 {attached_images}]{prepared.note}："
                            )
                        image_inputs.append(prepared.content)

    # 合并转发里的图片按可选视觉素材加载：优先复用磁盘缓存（避免 rkey 过期），
    # 超出上限或单张下载失败时退回占位符，不中断对转发正文的解释
    if forward_images:
        forward_limit = max(_MAX_IMAGES, _MAX_FORWARD_IMAGES)
        remaining_forward = max(0, forward_limit - attached_images)
        to_load = (
            forward_images[:remaining_forward]
            if endpoint.supports_vision and remaining_forward > 0
            else []
        )
        loaded_forward: list[PreparedImage | None] = []
        if to_load:
            with tracker.stage("读取图片"):
                loaded_forward = await asyncio.gather(
                    *(
                        _load_forward_image(
                            att,
                            idx,
                            cached_reply_images if from_reply else (),
                        )
                        for idx, (_, att, from_reply) in enumerate(to_load)
                    )
                )
        loaded_by_token = {
            token: prepared
            for (token, _, _), prepared in zip(to_load, loaded_forward, strict=True)
        }
        for token, att, _ in forward_images:
            prepared = loaded_by_token.get(token)
            if prepared is not None:
                attached_images += 1
                user_prompt = user_prompt.replace(token, f"[图片 {attached_images}]", 1)
                if prepared.note:
                    image_inputs.append(f"[图片 {attached_images}]{prepared.note}：")
                image_inputs.append(prepared.content)
            else:
                user_prompt = user_prompt.replace(token, f"[{att.kind}]", 1)

    # 卡片封面图按可选视觉素材加载：不支持视觉或下载失败时退回纯文本卡片，不中断解释
    if card_preview_url:
        preview_prepared: PreparedImage | None = None
        if endpoint.supports_vision and attached_images < _MAX_IMAGES:
            with tracker.stage("读取图片"):
                preview_prepared = await _load_optional_image(
                    card_preview_url, cached_reply_images
                )
        if preview_prepared is not None:
            attached_images += 1
            user_prompt = _strip_preview_token(
                user_prompt, f"[图片 {attached_images}]（卡片封面图）"
            )
            if preview_prepared.note:
                image_inputs.append(
                    f"[图片 {attached_images}]{preview_prepared.note}："
                )
            image_inputs.append(preview_prepared.content)
        else:
            user_prompt = _strip_preview_token(user_prompt)

    # 处理URL和PDF - 只从原始用户输入与卡片 jump_url 中提取链接
    if msg_urls:
        url = msg_urls[0]
        logger.info(f"处理URL: {url}")

        x_handled = False
        if (x_pid := x_site.post_id(url)) is not None:
            await UniMessage(Text("正在尝试打开链接")).send(reply_to=Reply(msg_id))
            proxy = resolve_card_proxy()
            try:
                with tracker.stage("读取链接"):
                    x_post = await x_site.read_post(
                        x_pid,
                        proxy=proxy,
                        bearer_token=config.zssm_x_bearer_token,
                    )
            except (PostGone, LinkCardError) as exc:
                # X 链接走专用安全链路，失败不回退到无限制的 Playwright/HEAD
                if has_non_url_text or attached_images:
                    user_prompt += (
                        f"\n<type: web_page, url: {url}>\n"
                        f"（未能读取该 X 帖子：{exc}，请根据已有的标题、描述、图片"
                        "或聊天上下文尽量解释，拿不准的直接说明）\n"
                        "</type: web_page>"
                    )
                    x_handled = True
                else:
                    return await UniMessage(Text(f"无法读取该 X 帖子：{exc}")).send(
                        reply_to=Reply(msg_id)
                    )
            else:
                post_media = x_site.images(x_post)[:_MAX_X_IMAGES]
                attached_map: dict[int, int] = {}
                if endpoint.supports_vision and post_media:
                    with tracker.stage("读取图片"):
                        loaded_x = await asyncio.gather(
                            *(
                                _load_x_media_image(media.url, proxy=proxy)
                                for media in post_media
                            )
                        )
                    for offset, prepared in enumerate(loaded_x):
                        if prepared is not None:
                            attached_images += 1
                            attached_map[offset] = attached_images
                            image_inputs.append(
                                f"[图片 {attached_images}]{prepared.note}："
                            )
                            image_inputs.append(prepared.content)
                x_text = x_site.format_post(x_post, attached_images=attached_map)
                if len(x_text) > config.zssm_web_max_chars:
                    x_text = (
                        x_text[: config.zssm_web_max_chars] + "\n...[内容过长已截断]"
                    )
                user_prompt += (
                    f"\n<type: web_page, url: {x_post.url}>\n"
                    f"{x_text}\n</type: web_page>"
                )
                x_handled = True

        if not x_handled:
            # 尝试检测链接内容类型
            content_type = ""
            try:
                async with httpx.AsyncClient() as client:
                    head_response = await client.head(url, follow_redirects=True)
                    content_type = head_response.headers.get("Content-Type", "").lower()
                    is_pdf = (
                        bool(_PDF_RE.match(url)) or "application/pdf" in content_type
                    )
                    logger.info(f"链接内容类型: {content_type} - {head_response.url}")
            except Exception:
                # 如果HEAD请求失败，使用URL后缀判断
                is_pdf = bool(_PDF_RE.match(url))

            is_image_url = content_type.startswith("image/")
            if is_image_url:
                # 图片直链不交给 Playwright 当网页抓，尽量直接交给视觉模型看
                img_loaded = False
                if endpoint.supports_vision and attached_images < _MAX_IMAGES:
                    with tracker.stage("读取图片"):
                        if (prepared := await _load_optional_image(url)) is not None:
                            attached_images += 1
                            user_prompt += f"\n[图片 {attached_images}]"
                            if prepared.note:
                                image_inputs.append(
                                    f"[图片 {attached_images}]{prepared.note}："
                                )
                            image_inputs.append(prepared.content)
                            img_loaded = True
                if not img_loaded and not has_non_url_text and not attached_images:
                    return await UniMessage(Text("无法获取页面内容")).send(
                        reply_to=Reply(msg_id)
                    )
            elif is_pdf:
                # 处理PDF链接
                await UniMessage(Text("正在尝试处理PDF文件")).send(
                    reply_to=Reply(msg_id)
                )

                with tracker.stage("读取链接"):
                    pdf_content = await process_pdf(url)
                if pdf_content:
                    user_prompt += (
                        f"\n<type: pdf, url: {url}>\n{pdf_content}\n</type: pdf>"
                    )
                elif has_non_url_text or attached_images:
                    user_prompt += (
                        f"\n<type: pdf, url: {url}>\n"
                        "（未能读取该 PDF 正文，请根据已有的标题、描述、图片或上下文"
                        "尽量解释，拿不准的直接说明）\n"
                        "</type: pdf>"
                    )
                else:
                    return await UniMessage(
                        Text("无法处理PDF文件，请检查文件是否有效且大小合适")
                    ).send(reply_to=Reply(msg_id))
            else:
                # 处理普通网页链接
                await UniMessage(Text("正在尝试打开链接")).send(reply_to=Reply(msg_id))

                with tracker.stage("读取链接"):
                    page_content = await process_web_page(url)
                if page_content:
                    user_prompt += (
                        f"\n<type: web_page, url: {url}>\n"
                        f"{page_content}\n</type: web_page>"
                    )
                else:
                    # 最后尝试作为PDF处理
                    with tracker.stage("读取链接"):
                        pdf_content = await process_pdf(url)
                    if pdf_content:
                        user_prompt += (
                            f"\n<type: pdf, url: {url}>\n{pdf_content}\n</type: pdf>"
                        )
                    elif has_non_url_text or attached_images:
                        user_prompt += (
                            f"\n<type: web_page, url: {url}>\n"
                            "（未能打开该链接获取网页正文，请根据已有的标题、描述、图片"
                            "或聊天上下文尽量解释，拿不准的直接说明）\n"
                            "</type: web_page>"
                        )
                    else:
                        return await UniMessage(Text("无法获取页面内容")).send(
                            reply_to=Reply(msg_id)
                        )

    # 如果处理了URL/PDF或图片, 更新反应
    if msg_urls or attached_images:
        await _react("314", msg_id, event, bot)

    # 附带被解释内容之前的几条聊天，更早的交给模型用工具自己翻。
    # 回复了某条就锚在那条上，否则锚在命令本身之前
    anchor_id = (
        str(reply.id)
        if reply is not None
        else (fallback_record.message_id if fallback_record is not None else "")
    )
    window = (
        HistoryWindow.at_message(scope, anchor_id, with_images=endpoint.supports_vision)
        if anchor_id
        else HistoryWindow.at_now(scope, msg_id, with_images=endpoint.supports_vision)
    )
    if window and (context := window.recent(config.zssm_context_size)):
        user_prompt = (
            f"<type: context>\n{window.format(context)}\n</type: context>\n"
            f"{user_prompt}"
        )

    logger.info(f"最终用户提示: \n{user_prompt}")

    # 生成AI响应
    prompt = [user_prompt, *image_inputs] if image_inputs else user_prompt
    response = await generate_ai_response(system_prompt, prompt, tracker, window)
    # 如果失败，进行一次重试
    if response is None:
        logger.warning("AI 回复解析失败，正在重试...")
        response = await generate_ai_response(system_prompt, prompt, tracker, window)

    if response is None:
        return await UniMessage(Text("AI 回复解析失败, 请重试")).send(
            reply_to=Reply(msg_id)
        )

    await _react("144", msg_id, event, bot)
    await send_answer(response, tracker, window, reply_to=reply)
