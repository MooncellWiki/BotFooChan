"""引用剥离、来源缓存与 OpenClaw 分层安全切分回归测试。"""

import unittest

import nonebot

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init(_env_file=None, driver="~fastapi+~httpx+~websockets")
    from nonebot.adapters.discord import Adapter as DiscordAdapter
    from nonebot.adapters.qq import Adapter as QQAdapter

    driver = nonebot.get_driver()
    driver.register_adapter(QQAdapter)
    driver.register_adapter(DiscordAdapter)
    nonebot.load_plugins("src/providers")
    nonebot.load_plugin("src.plugins.chat")

from pydantic_ai.messages import (
    Citation,
    ContentCitationAnchor,
    MarkerCitationAnchor,
    ModelRequest,
    ModelResponse,
    NativeToolCallPart,
    NativeToolReturnPart,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
    WebCitationSource,
)
from pydantic_ai.models.openai._citations import map_responses_citations_for_replay

from src.plugins.chat.send import (
    _coalesce_text_run,
    _pack_to_budget,
    _Segment,
    parse_blocks,
)
from src.plugins.chat.sources import SourceStore, detect_link_intent
from src.providers.llm.citations import (
    ExtractedSource,
    clean_sections_for_display,
    extract_response_citations,
    strip_tracking_utm,
)
from src.providers.llm.text import split_long_text, strip_markdown
from src.providers.llm.transcript import AnswerSection, Source, ToolSection
from src.providers.platform.chunking import (
    chunk_code_block,
    chunk_plain_text,
    find_protected_spans,
)
from src.providers.platform.long_message import split_text as discord_split_text

# 模拟现场 375 字符中文 percent-encoded 新闻 URL
_HANGZHOU_URL = (
    "https://global.hk01.com/%E5%8D%B3%E6%97%B6%E4%B8%AD%E5%9B%BD/60426554/"
    "%E6%9D%AD%E5%B7%9E%E9%97%B9%E5%B8%82%E6%92%9E%E4%BA%BA-25%E5%B2%81"
    "%E7%94%B7%E5%8F%B8%E6%9C%BA%E8%A2%AB%E6%8D%95-%E8%AD%A6%E6%96%B9"
    "%E6%8E%92%E9%99%A4%E9%85%92%E9%A9%BE%E5%AB%8C%E7%96%91-%E5%8E%9F"
    "%E5%9B%A0%E8%B0%83%E6%9F%A5%E4%B8%AD?utm_source=openai"
)
_HANGZHOU_CLEAN_URL = strip_tracking_utm(_HANGZHOU_URL)
_RG_URL = (
    "https://www.researchgate.net/publication/"
    "270479910_The_Routine_of_Mass_Murder_in_China"
)


class CitationExtractionTests(unittest.TestCase):
    def test_strip_openai_marker_citations_and_preserve_raw_history(self) -> None:
        rg_link = f"[researchgate.net]({_RG_URL})"
        hk_link = f"[global.hk01.com]({_HANGZHOU_URL})"
        raw_text = (
            f"- 未涉及女性作案者的案件：158起，占95.76%\n"
            f"- 32起公共场所案件中，仅1起涉及女性。({rg_link})\n\n"
            "不过这是大规模杀人案件的统计，不仅限于开车撞人。\n\n"
            "另外图里还存在统计口径问题，2026年12月28日杭州这起，警方只通报了排除酒驾，"
            f"事故原因仍在调查，尚未认定是故意撞人。({hk_link})\n\n"
            "所以男性占绝大多数有研究支持，但「每次都是男的」并不能由此证明。"
        )
        rg_start = raw_text.index(rg_link)
        hk_start = raw_text.index(hk_link)

        raw_provider_citations = [
            {
                "type": "url_citation",
                "url": _RG_URL,
                "title": "The Routine of Mass Murder in China",
                "start_index": rg_start,
                "end_index": rg_start + len(rg_link),
            },
            {
                "type": "url_citation",
                "url": _HANGZHOU_URL,
                "title": "杭州闹市撞人警方排除酒驾",
                "start_index": hk_start,
                "end_index": hk_start + len(hk_link),
            },
        ]
        part = TextPart(
            content=raw_text,
            id="msg_1",
            provider_name="openai",
            provider_details={"citations": raw_provider_citations},
            citations=[
                Citation(
                    sources=[
                        WebCitationSource(
                            url=_RG_URL,
                            title="The Routine of Mass Murder in China",
                        )
                    ],
                    anchor=MarkerCitationAnchor(
                        start=rg_start, end=rg_start + len(rg_link)
                    ),
                ),
                Citation(
                    sources=[
                        WebCitationSource(
                            url=_HANGZHOU_URL,
                            title="杭州闹市撞人警方排除酒驾",
                        )
                    ],
                    anchor=MarkerCitationAnchor(
                        start=hk_start, end=hk_start + len(hk_link)
                    ),
                ),
            ],
        )
        messages = [
            ModelRequest(parts=[UserPromptPart(content="这图里的统计是真的吗")]),
            ModelResponse(parts=[part]),
        ]

        extracted = extract_response_citations(messages, raw_text, strip_inline=True)

        # 1. 展示文本不再带链接与双层括号
        assert "http" not in extracted.display_text
        assert "()" not in extracted.display_text
        assert "仅1起涉及女性。" in extracted.display_text
        assert "尚未认定是故意撞人。" in extracted.display_text
        assert len(extracted.sources) == 2
        assert extracted.sources[0].origin == "cited"

        # 2. 原始 TextPart 完好无损，Responses 回放仍能重建两条 url_citation
        assert part.content == raw_text
        replayed = map_responses_citations_for_replay(
            part.provider_details["citations"], part.content
        )
        assert len(replayed) == 2

    def test_multi_citation_in_shared_parens_cleaned_completely(self) -> None:
        a = "[a.com](https://a.com/1?utm_source=openai)"
        b = "[b.com](https://b.com/2?utm_source=openai)"
        raw = f"统计如下。({a}, {b})"
        a_start = raw.index(a)
        b_start = raw.index(b)
        part = TextPart(
            content=raw,
            citations=[
                Citation(
                    sources=[
                        WebCitationSource(url="https://a.com/1?utm_source=openai")
                    ],
                    anchor=MarkerCitationAnchor(start=a_start, end=a_start + len(a)),
                ),
                Citation(
                    sources=[
                        WebCitationSource(url="https://b.com/2?utm_source=openai")
                    ],
                    anchor=MarkerCitationAnchor(start=b_start, end=b_start + len(b)),
                ),
            ],
        )
        extracted = extract_response_citations(
            [ModelResponse(parts=[part])], raw, strip_inline=True
        )
        assert extracted.display_text == "统计如下。"
        assert len(extracted.sources) == 2

    def test_keep_grammatical_inline_label_when_not_parenthesized(self) -> None:
        link = f"[香港01]({_HANGZHOU_URL})"
        raw = f"据{link}报道，警方已排除酒驾。"
        start = raw.index(link)
        part = TextPart(
            content=raw,
            citations=[
                Citation(
                    sources=[WebCitationSource(url=_HANGZHOU_URL, title="香港01")],
                    anchor=MarkerCitationAnchor(start=start, end=start + len(link)),
                )
            ],
        )
        extracted = extract_response_citations(
            [ModelResponse(parts=[part])], raw, strip_inline=True
        )
        assert extracted.display_text == "据香港01报道，警方已排除酒驾。"

    def test_anthropic_content_citation_anchor_never_deletes_prose(self) -> None:
        raw = "警方通报排除了酒驾嫌疑，事故原因仍在进一步调查。"
        part = TextPart(
            content=raw,
            citations=[
                Citation(
                    sources=[WebCitationSource(url=_HANGZHOU_URL, title="香港01")],
                    anchor=ContentCitationAnchor(start=0, end=len(raw)),
                )
            ],
        )
        extracted = extract_response_citations(
            [ModelResponse(parts=[part])], raw, strip_inline=True
        )
        assert extracted.display_text == raw
        assert len(extracted.sources) == 1

    def test_pre_tool_text_part_is_not_reinjected(self) -> None:
        final_text = f"查到了，结论如下。([researchgate.net]({_RG_URL}))"
        link = f"[researchgate.net]({_RG_URL})"
        start = final_text.index(link)
        response = ModelResponse(
            parts=[
                TextPart(content="我先帮你搜一下。"),
                NativeToolCallPart(tool_name="web_search", args={"query": "mass"}),
                NativeToolReturnPart(
                    tool_name="web_search", content={"status": "completed"}
                ),
                TextPart(
                    content=final_text,
                    citations=[
                        Citation(
                            sources=[WebCitationSource(url=_RG_URL, title="RG")],
                            anchor=MarkerCitationAnchor(
                                start=start, end=start + len(link)
                            ),
                        )
                    ],
                ),
            ]
        )
        extracted = extract_response_citations(
            [response], final_text, strip_inline=True
        )
        assert extracted.display_text == "查到了，结论如下。"
        assert "我先帮你搜一下" not in extracted.display_text

    def test_explicit_links_preserves_bare_url_with_marker_anchor(self) -> None:
        raw = f"原文链接在这：\n{_HANGZHOU_URL}"
        start = raw.index(_HANGZHOU_URL)
        part = TextPart(
            content=raw,
            citations=[
                Citation(
                    sources=[WebCitationSource(url=_HANGZHOU_URL, title="香港01")],
                    anchor=MarkerCitationAnchor(
                        start=start, end=start + len(_HANGZHOU_URL)
                    ),
                )
            ],
        )
        extracted = extract_response_citations(
            [ModelResponse(parts=[part])], raw, strip_inline=False
        )
        assert _HANGZHOU_URL in extracted.display_text

    def test_fallback_strips_unannotated_openai_citations_outside_code(self) -> None:
        raw = (
            f"结论一。([global.hk01.com]({_HANGZHOU_URL}))【4:1†source】\n\n"
            f"```text\n([global.hk01.com]({_HANGZHOU_URL}))\n```"
        )
        extracted = extract_response_citations(
            [ModelResponse(parts=[TextPart(content=raw)])], raw, strip_inline=True
        )
        prose, code = extracted.display_text.split("```text")
        assert prose.strip() == "结论一。"
        assert _HANGZHOU_URL in code

    def test_json_string_tool_return_sources_are_collected(self) -> None:
        tool_json = '[{"title": "阿尔托莉雅", "url": "https://fgo.wiki/w/阿尔托莉雅"}]'
        messages = [
            ModelRequest(
                parts=[
                    ToolReturnPart(
                        tool_name="mw_quick_search",
                        content=tool_json,
                        tool_call_id="c1",
                    )
                ]
            ),
            ModelResponse(parts=[TextPart(content="找到相关词条了。")]),
        ]
        extracted = extract_response_citations(
            messages, "找到相关词条了。", strip_inline=True
        )
        assert len(extracted.sources) == 1
        assert extracted.sources[0].url == "https://fgo.wiki/w/阿尔托莉雅"
        assert extracted.sources[0].origin == "consulted"

    def test_clean_sections_for_display_hides_sources_in_folded_image(self) -> None:
        sections = [
            ToolSection(
                name="web_search",
                sources=[Source(url=_RG_URL, title="RG")],
            ),
            AnswerSection(f"结论。([researchgate.net]({_RG_URL}))"),
        ]
        cleaned = clean_sections_for_display(sections, "结论。", hide_web_sources=True)
        tool_sec = next(s for s in cleaned if isinstance(s, ToolSection))
        ans_sec = next(s for s in cleaned if isinstance(s, AnswerSection))
        assert tool_sec.sources == []
        assert ans_sec.text == "结论。"


class StripMarkdownAndUrlTests(unittest.TestCase):
    def test_no_double_parens_and_clean_utm(self) -> None:
        text = (
            f"仅1起涉及女性。([researchgate.net]({_RG_URL}))\n"
            f"尚未认定是故意撞人。([global.hk01.com]({_HANGZHOU_URL}))"
        )
        cleaned = strip_markdown(text)
        assert "((" not in cleaned
        assert "))" not in cleaned
        assert "utm_source=openai" not in cleaned
        assert f"({_RG_URL})" in cleaned
        assert f"({_HANGZHOU_CLEAN_URL})" in cleaned

    def test_url_special_chars_and_balanced_parens_protected(self) -> None:
        raw = (
            "看这个 https://x.org/a**b**c?x=~~xy~~&sig=abc&utm_source=openai#top 和 "
            "[Wiki](https://en.wikipedia.org/wiki/Fate/Grand_Order_(game))"
        )
        cleaned = strip_markdown(raw)
        assert "https://x.org/a**b**c?x=~~xy~~&sig=abc#top" in cleaned
        assert "Wiki (https://en.wikipedia.org/wiki/Fate/Grand_Order_(game))" in cleaned


class ChunkingAndBudgetTests(unittest.TestCase):
    def test_screenshot_long_url_never_split_and_breaks_cleanly_before_url(
        self,
    ) -> None:
        # 场景 A：387 字略超 350 软上限（<=15% 容差），整段保留不断链
        prose = (
            "另外图里还存在统计口径问题，2026年12月28日杭州这起，警方只通报了排除酒驾，"
            "事故原因仍在调查，尚未认定是故意撞人。"
        )
        raw_mild = f"{prose}({_HANGZHOU_CLEAN_URL})"
        chunks_mild = split_long_text(raw_mild, 350, hard_limit=4000)
        assert chunks_mild == [raw_mild]

        # 场景 B：超长 460 字编码 URL 超过容差，切点落在正文句号后，完整 URL 独立成条
        huge_url = _HANGZHOU_CLEAN_URL + "%E8%B0%83%E6%9F%A5" * 10
        raw_huge = f"{prose}({huge_url})"
        chunks_huge = split_long_text(raw_huge, 350, hard_limit=4000)
        assert len(chunks_huge) == 2
        assert chunks_huge[0] == prose
        assert chunks_huge[1] == f"({huge_url})"

    def test_short_prefix_plus_long_url_stays_in_single_chunk(self) -> None:
        raw = f"香港01原文\n{_HANGZHOU_CLEAN_URL}"
        chunks = chunk_plain_text(raw, soft_limit=350, hard_limit=4000)
        assert len(chunks) == 1
        assert _HANGZHOU_CLEAN_URL in chunks[0]

    def test_url_exceeding_soft_limit_stays_intact_below_hard_limit(self) -> None:
        long_url = "https://example.com/" + "a" * 580
        chunks = chunk_plain_text(long_url, soft_limit=350, hard_limit=1900)
        assert chunks == [long_url]

    def test_code_block_chunking_preserves_indentation(self) -> None:
        lines = ["def demo(flag: bool) -> None:"] + [
            f"    if flag:\n        step_{i}()  # " + "x" * 60 for i in range(15)
        ]
        code = "\n".join(lines)
        chunks = chunk_code_block(code, soft_limit=400, hard_limit=1900)
        assert len(chunks) > 1
        # 拼接还原必须与原代码逐字符一致
        assert "\n".join(chunks) == code

    def test_pack_to_budget_respects_hard_limit_and_protects_links(self) -> None:
        # 6 段 350 字正文在 hard_limit=1900 下绝不会被合成 2110 字超长消息
        segs = [_Segment("text", text="文" * 350) for _ in range(6)]
        packed = _pack_to_budget(segs, max_messages=1, hard_limit=1900)
        for item in packed:
            assert len(item.text) <= 1900

        # 有普通段落和独立链接块时，优先合并普通段落而非把链接粘进正文
        mixed = [
            _Segment("text", text="第一段说明。"),
            _Segment("text", text="第二段说明。"),
            _Segment("link", text=_HANGZHOU_CLEAN_URL),
            _Segment("text", text="最后总结一句。"),
        ]
        packed_mixed = _pack_to_budget(mixed, max_messages=3, hard_limit=4000)
        assert len(packed_mixed) == 3
        assert _HANGZHOU_CLEAN_URL in [m.text for m in packed_mixed]

    def test_discord_long_message_splitter_protects_urls_and_enforces_limit(
        self,
    ) -> None:
        text = (
            ("这是一段很长的背景说明。" * 80) + "\n" + _HANGZHOU_CLEAN_URL + "\n收尾。"
        )
        chunks = discord_split_text(text, limit=1900)
        assert all(len(c) <= 1900 for c in chunks)
        assert any(_HANGZHOU_CLEAN_URL in c for c in chunks)

    def test_property_no_cut_inside_protected_url(self) -> None:
        samples = [
            f"开头。{_HANGZHOU_CLEAN_URL} 结尾。",
            f"{'甲' * 120}。{_RG_URL} {'乙' * 220}。{_HANGZHOU_CLEAN_URL}",
            f"参考 {_RG_URL} 和 {_HANGZHOU_CLEAN_URL}，以及 https://fgo.wiki/w/首页。",
        ]
        for sample in samples:
            for soft in (80, 150, 350):
                chunks = chunk_plain_text(sample, soft_limit=soft, hard_limit=2000)
                urls = [
                    sample[sp.start : sp.end]
                    for sp in find_protected_spans(sample)
                    if sp.kind == "url"
                ]
                for url in urls:
                    assert any(url in c for c in chunks), (
                        f"soft={soft} 时 URL 被拆断：{url}"
                    )

    def test_coalesce_preserves_multiline_code_and_standalone_link(self) -> None:
        answer = (
            f"这里是结论。\n\n{_HANGZHOU_CLEAN_URL}\n\n"
            "```python\ndef foo():\n    return 42\n```"
        )
        blocks = parse_blocks(answer)
        segs = [
            _Segment(
                "code"
                if b.kind == "code"
                else ("link" if b.content.startswith("http") else "text"),
                text=b.content,
            )
            for b in blocks
        ]
        out = _coalesce_text_run(segs, segment_max_chars=350, hard_limit=4000)
        assert [s.kind for s in out] == ["text", "link", "code"]
        assert out[1].text == _HANGZHOU_CLEAN_URL
        assert out[2].text == "def foo():\n    return 42"


class SourceStoreAndIntentTests(unittest.TestCase):
    def test_detect_link_intent(self) -> None:
        assert detect_link_intent("这图里的统计是真的吗") == "default"
        assert detect_link_intent("简单说下结论，不要发链接") == "default"
        assert detect_link_intent("这个链接打不开是怎么回事") == "default"
        assert (
            detect_link_intent("帮我查一下杭州那起新闻，顺便把原文链接发我")
            == "explicit_links"
        )
        assert detect_link_intent("出处？") == "explicit_links"
        assert detect_link_intent("刚才那篇论文链接发一下") == "explicit_links"
        assert detect_link_intent("source?") == "explicit_links"

    def test_source_store_lookup_by_msg_id_seq_and_keyword(self) -> None:
        store = SourceStore(max_answers=10)
        scope_a = ("QQ", "bot1", "group_1")
        scope_b = ("QQ", "bot1", "group_2")
        src = ExtractedSource(
            url=_HANGZHOU_URL, title="杭州闹市撞人警方排除酒驾", origin="cited"
        )
        entry = store.save(
            scope_a,
            "杭州这起警方只通报了排除酒驾。",
            [src],
            msg_ids=["m1", "m2"],
            seqs=[101, 102],
        )
        assert entry is not None
        assert store.find_by_msg_id(scope_a, "m2") == entry
        assert store.find_by_seq(scope_a, 101) == entry
        assert store.find_by_msg_id(scope_b, "m2") is None
        assert store.search(scope_a, "杭州") == [entry]
        assert store.search(scope_b, "杭州") == []

    def test_get_answer_sources_tool_returns_exact_clean_url(self) -> None:
        import asyncio

        from pydantic_ai import Agent
        from pydantic_ai.models.test import TestModel

        store = SourceStore(max_answers=10)
        scope_a = ("QQ", "bot1", "group_1")
        src = ExtractedSource(
            url=_HANGZHOU_URL, title="杭州闹市撞人警方排除酒驾", origin="cited"
        )
        store.save(
            scope_a,
            "杭州这起警方只通报了排除酒驾。",
            [src],
            msg_ids=["m1"],
            seqs=[353],
        )

        agent: Agent[None, str] = Agent(TestModel())
        store.register(agent, scope_key=scope_a, reply_id="m1")
        tool = agent._function_toolset.tools["get_answer_sources"]

        res_reply = asyncio.run(tool.function())
        assert _HANGZHOU_CLEAN_URL in res_reply
        assert "utm_source=openai" not in res_reply

        res_seq = asyncio.run(tool.function(message_seq=353))
        assert "#353" in res_seq
        assert _HANGZHOU_CLEAN_URL in res_seq

        res_miss = asyncio.run(tool.function(message_seq=999))
        assert "没有找到 #999" in res_miss


if __name__ == "__main__":
    unittest.main()
