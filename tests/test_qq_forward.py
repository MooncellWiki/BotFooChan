"""QQ 官方机器人合并转发消息解析与图片提取回归测试。"""

import unittest
from unittest.mock import AsyncMock, patch

import nonebot

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init(_env_file=None, driver="~fastapi+~httpx+~websockets")
    from nonebot.adapters.discord import Adapter as DiscordAdapter
    from nonebot.adapters.feishu import Adapter as FeishuAdapter
    from nonebot.adapters.qq import Adapter as QQAdapter

    driver = nonebot.get_driver()
    driver.register_adapter(QQAdapter)
    driver.register_adapter(FeishuAdapter)
    driver.register_adapter(DiscordAdapter)
    nonebot.load_plugin("nonebot_plugin_localstore")
    nonebot.load_plugin("nonebot_plugin_alconna")
    nonebot.load_plugin("nonebot_plugin_htmlrender")
    nonebot.load_plugins("src/providers")
    nonebot.load_plugin("src.plugins.chat")
    nonebot.load_plugin("src.plugins.zssm")

from nonebot_plugin_alconna.uniseg import Emoji, Image, Text, UniMessage
from pydantic_ai import BinaryContent

from src.plugins.chat.handler import Quote, _build_prompt, _extract_text_and_images
from src.plugins.chat.rule import match_wake_word
from src.plugins.zssm.handle import _extract_uni_message, _load_forward_image
from src.providers.chat_history.buffer import Recorder
from src.providers.chat_history.window import format_record
from src.providers.llm import ModelEndpoint
from src.providers.llm.media import PreparedImage
from src.providers.platform.qq_forward import (
    MAX_FORWARD_IMAGES,
    QQForwardAttachment,
    extract_qq_forward,
    is_qq_forward_header,
    parse_qq_forward,
    qq_media_fileid,
)

SCREENSHOT_SAMPLE = (
    "[群聊的聊天记录]\n"
    "=== 消息 1 ===\n"
    "[发送者] Yun.\n"
    "[附件1] 类型:图片 文件名:B2FAE3A40AF2D8A3D2F0C9014056FA3E.jpg 尺寸:641x800 "
    "大小:55.2KB URL:https://multimedia.nt.qq.com.cn/download?appid=1407"
    "&fileid=FILEID_1&rkey=RKEY_1&spec=0\n"
    "\n"
    "=== 消息 2 ===\n"
    "[消息内容] 小米宣发无敌了\n"
    "[发送者] Yun.\n"
    "\n"
    "=== 消息 3 ===\n"
    "[消息内容] 还真是\n"
    "[发送者] 布奇烤肉\n"
    "\n"
    "=== 消息 4 ===\n"
    "[发送者] 布奇烤肉\n"
    "[附件1] 类型:图片 文件名:1F40E1689D62DC5B7DEBEE29B14838D3.jpg 尺寸:1320x914 "
    "大小:120.5KB URL:https://multimedia.nt.qq.com.cn/download?appid=1407"
    "&fileid=FILEID_2&rkey=RKEY_2&spec=0\n"
)


class _DummyEvent:
    class author:
        username = "村正"

    def get_user_id(self) -> str:
        return "u1"

    def get_session_id(self) -> str:
        return "group_g1_u1"


class QQForwardParserTests(unittest.TestCase):
    def test_basic_forward_with_images(self) -> None:
        fwd = parse_qq_forward(SCREENSHOT_SAMPLE)
        assert fwd is not None
        assert fwd.title == "[群聊的聊天记录]"
        assert len(fwd.entries) == 4
        assert len(fwd.images) == 2
        assert qq_media_fileid(fwd.images[0].url) == "FILEID_1"
        assert qq_media_fileid(fwd.images[1].url) == "FILEID_2"

        compact = fwd.format_text(compact=True)
        assert compact == (
            "[群聊的聊天记录] Yun.: [图片 1] | Yun.: 小米宣发无敌了 | "
            "布奇烤肉: 还真是 | 布奇烤肉: [图片 2]"
        )
        assert "multimedia.nt.qq.com.cn" not in compact

        multiline = fwd.format_text(compact=False)
        assert multiline == (
            "[群聊的聊天记录]\n"
            "Yun.: [图片 1]\n"
            "Yun.: 小米宣发无敌了\n"
            "布奇烤肉: 还真是\n"
            "布奇烤肉: [图片 2]"
        )

    def test_nested_forward_extracts_deep_images(self) -> None:
        raw = (
            "[群聊的聊天记录]\n"
            "=== 消息 1 ===\n"
            "[消息内容] [群聊的聊天记录]\n"
            "[发送者] AVICII\n"
            "[消息类型] 合并转发消息\n"
            "[关联消息]\n"
            "--- 第1条 ---\n"
            "    [消息内容] [群聊的聊天记录]\n"
            "    [发送者] 「\n"
            "    [消息类型] 合并转发消息\n"
            "    [关联消息]\n"
            "    --- 第1条 ---\n"
            "        [发送者] 大角牛\n"
            "        [附件1] 类型:图片 文件名:4211D4C5EC0416C5E633CE11C8362E9F.png "
            "URL:https://multimedia.nt.qq.com.cn/download?fileid=NEST_1&rkey=A\n"
            "    --- 第2条 ---\n"
            "        [发送者] 大角牛\n"
            "        [附件1] 类型:图片 文件名:6332A477C2C9CDF0B28BCADBA3B675FE.png "
            "URL:https://multimedia.nt.qq.com.cn/download?fileid=NEST_2&rkey=B\n"
        )
        fwd = parse_qq_forward(raw)
        assert fwd is not None
        assert [qq_media_fileid(img.url) for img in fwd.images] == [
            "NEST_1",
            "NEST_2",
        ]
        text = fwd.format_text(compact=False)
        assert "大角牛: [图片 1]" in text
        assert "大角牛: [图片 2]" in text
        assert "multimedia.nt.qq.com.cn" not in text

    def test_mixed_attachments_inline_emoji_and_quote(self) -> None:
        msg = UniMessage(
            [
                Text(
                    "[Su1sei的聊天记录]\n"
                    "=== 消息 1 ===\n"
                    "[消息内容] （走进群聊）\r\r\r哈西里搜尼哟"
                ),
                Emoji("123", name="[大笑]"),
                Text(
                    "\n[发送者] Alice\n"
                    "[附件1] 类型:动图 文件名:2DDE1BBC0A6EED794FB51FA634CE91C8.gif "
                    "URL:https://multimedia.nt.qq.com.cn/download?fileid=GIF_1&rkey=R\n"
                    "\n=== 消息 2 ===\n"
                    "[消息内容] 笑死我了 https://example.com/post/1\n"
                    "[发送者] Bob\n"
                    "[关联消息]\n"
                    "--- 第1条 ---\n"
                    "    [消息内容] 原消息文本\n"
                    "    [消息类型] 引用消息\n"
                    "\n=== 消息 3 ===\n"
                    "[消息内容] "
                ),
                Text(
                    "\n[发送者] Carol\n"
                    "[附件1] 类型:视频 文件名:c091eb36727df96b93da6746eb5462e6.mp4 "
                    "URL:https://multimedia.nt.qq.com.cn/download?appid=1415&rkey=V\n"
                    "[附件2] 类型:文件 文件名:1c689f58edd3752aa808d8a9f2f36503.mp4 "
                    "大小:364.6KB\n"
                    "[附件3] 类型:文件 文件名:活动统计.xlsx 大小:12.0KB\n"
                ),
            ]
        )
        fwd = extract_qq_forward(msg)
        assert fwd is not None
        assert fwd.title == "[Su1sei的聊天记录]"
        assert len(fwd.images) == 1
        assert fwd.images[0].kind == "动图"

        text = fwd.format_text(compact=False)
        assert "[大笑]" in text
        assert "[图片 1]" in text
        assert "[视频]" in text
        assert "[文件]" in text
        assert "[文件: 活动统计.xlsx]" in text
        assert "https://example.com/post/1" in text
        assert "↳ 引用: 原消息文本" in text
        assert "multimedia.nt.qq.com.cn" not in text

    def test_max_images_cap_drops_numbering_beyond_limit(self) -> None:
        lines = ["[群聊的聊天记录]"]
        for i in range(1, 26):
            lines.extend(
                [
                    f"=== 消息 {i} ===",
                    f"[发送者] User{i}",
                    f"[附件1] 类型:图片 文件名:img{i}.jpg "
                    f"URL:https://multimedia.nt.qq.com.cn/download?fileid=F{i}&rkey=K",
                    "",
                ]
            )
        fwd = parse_qq_forward("\n".join(lines))
        assert fwd is not None
        assert len(fwd.images) == 25
        compact = fwd.format_text(compact=True, max_images=MAX_FORWARD_IMAGES)
        assert f"[图片 {MAX_FORWARD_IMAGES}]" in compact
        assert f"[图片 {MAX_FORWARD_IMAGES + 1}]" not in compact
        assert f"User{MAX_FORWARD_IMAGES + 1}: [图片]" in compact

    def test_card_inside_forward(self) -> None:
        raw = (
            "[群聊的聊天记录]\n"
            "=== 消息 1 ===\n"
            "[消息内容] [卡片消息] 图文H5\n"
            "source: 哔哩哔哩\n"
            "source_logo: https://open.gtimg.cn/icon.png\n"
            "title: 测试视频标题\n"
            "jump_url: https://b23.tv/abc123\n"
            "preview: https://i0.hdslb.com/cover.jpg\n"
            "[发送者] 小明\n"
        )
        fwd = parse_qq_forward(raw)
        assert fwd is not None
        assert len(fwd.images) == 1
        assert fwd.images[0].url == "https://i0.hdslb.com/cover.jpg"
        text = fwd.format_text(compact=False)
        assert "https://b23.tv/abc123" in text
        assert "https://open.gtimg.cn/icon.png" not in text
        assert "[图片 1]" in text

    def test_non_forward_not_matched(self) -> None:
        assert parse_qq_forward("普通群聊消息") is None
        assert parse_qq_forward("[群聊的聊天记录] 哈哈") is None
        assert parse_qq_forward("[群聊的聊天记录]\n随便写一行") is None
        assert parse_qq_forward("[卡片消息] 小程序\ntitle: 测试") is None
        assert is_qq_forward_header("[群聊的聊天记录] Yun.: [图片 1]")
        assert is_qq_forward_header("[Su1sei的聊天记录]")
        assert is_qq_forward_header("[卡片消息] 合并转发消息")
        assert not is_qq_forward_header("[卡片消息] 小程序")
        assert not is_qq_forward_header("普通消息")


class QQForwardIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_history_chat_handler_and_zssm(self) -> None:
        msg = UniMessage.text(SCREENSHOT_SAMPLE)
        rec = Recorder(size=10)
        stored = rec.record_event(_DummyEvent(), msg, "m1", ref_id="ref1")  # type: ignore[arg-type]
        assert stored is not None
        assert len(stored.images) == 2

        line = format_record(stored)
        assert "(img#1/1, img#1/2)" in line
        assert "Yun.: [图片 1]" in line
        assert "小米宣发无敌了" in line
        assert "布奇烤肉: [图片 2]" in line
        assert "multimedia.nt.qq.com.cn" not in line

        chat_text, chat_imgs = _extract_text_and_images(msg)
        assert len(chat_imgs) == 2
        assert "Yun.: [图片 1]" in chat_text
        assert "multimedia.nt.qq.com.cn" not in chat_text

        # Named forward containing nickname must not trigger wakeup
        with patch("src.plugins.chat.rule.wake_words", return_value=["芙芙"]):
            wake_msg = UniMessage.text(
                "[Su1sei的聊天记录]\n=== 消息 1 ===\n"
                "[消息内容] 芙芙帮我看看\n[发送者] Su1sei\n"
            )
            assert match_wake_word(wake_msg) is None

        # zssm extracts forward images as optional tokens and leaves msg_urls clean
        img_list: list[Image] = []
        extracted = _extract_uni_message(msg, img_list, token_prefix="REPLY_FWD")
        assert img_list == []
        assert extracted.urls == []
        assert len(extracted.forward_images) == 2
        assert extracted.has_non_url_text
        assert "\x00REPLY_FWD_IMG_1\x00" in extracted.display
        assert "\x00REPLY_FWD_IMG_2\x00" in extracted.display

        # zssm cache matching by fileid even when rkey rotates
        rotated_att = QQForwardAttachment(
            kind="图片",
            url=(
                "https://multimedia.nt.qq.com.cn/download?appid=1407"
                "&fileid=FILEID_1&rkey=NEW_RKEY&spec=0"
            ),
        )
        fake_prepared = PreparedImage(
            content=BinaryContent(data=b"fakejpg", media_type="image/jpeg")
        )
        with patch(
            "src.plugins.zssm.handle.image_cache.load",
            new=AsyncMock(return_value=fake_prepared),
        ) as mock_load:
            loaded = await _load_forward_image(rotated_att, 0, stored.images)
            assert loaded is fake_prepared
            mock_load.assert_awaited_once_with(stored.images[0])

        # chat._build_prompt with cached forward, uncached forward, and fallback record
        endpoint = ModelEndpoint(
            name="gpt-4o",
            base_url="https://example.com",
            api_key="k",
            vision=True,
        )
        with patch(
            "src.plugins.chat.handler.image_cache.load",
            new=AsyncMock(return_value=fake_prepared),
        ) as mock_chat_load:
            prompt = await _build_prompt(
                UniMessage.text("这两张图讲了什么"),
                Quote(name="村正", message=msg, cached_images=stored.images),
                endpoint,
            )
            assert isinstance(prompt, list)
            assert len(prompt) == 3
            assert "Yun.: [图片 1]" in str(prompt[0])
            assert "布奇烤肉: [图片 2]" in str(prompt[0])
            assert "multimedia.nt.qq.com.cn" not in str(prompt[0])
            assert mock_chat_load.await_count == 2

        with patch(
            "src.plugins.chat.handler.prepare_model_images",
            new=AsyncMock(return_value=[fake_prepared, fake_prepared]),
        ) as mock_prep:
            prompt_uncached = await _build_prompt(
                UniMessage.text("看看图"),
                Quote(name="村正", message=msg, cached_images=()),
                endpoint,
            )
            assert isinstance(prompt_uncached, list)
            assert len(prompt_uncached) == 3
            mock_prep.assert_awaited_once()

        with patch(
            "src.plugins.chat.handler.image_cache.load",
            new=AsyncMock(return_value=fake_prepared),
        ) as mock_fb_load:
            prompt_fb = await _build_prompt(
                UniMessage.text("看看图"),
                Quote(
                    name="村正",
                    message=UniMessage.text(stored.text),
                    cached_images=stored.images,
                ),
                endpoint,
            )
            assert isinstance(prompt_fb, list)
            assert len(prompt_fb) == 3
            assert "小米宣发无敌了" in str(prompt_fb[0])
            assert mock_fb_load.await_count == 2


if __name__ == "__main__":
    unittest.main()
