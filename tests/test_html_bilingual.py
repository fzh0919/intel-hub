"""Offline tests for ZH/EN Dual-DOM rendering of morning and evening HTML briefings."""

from __future__ import annotations

import asyncio
import re
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from bs4 import BeautifulSoup

from src.pipeline import html_translator
from src.pipeline.briefing_html import render_evening_issue, render_morning_issue
from src.pipeline.html_i18n import format_en_masthead_date, rail_short, section_count_en
from src.pipeline.html_options import HtmlOptions
from src.pipeline.html_renderer import render_evening_html, render_morning_html
from src.pipeline.html_script import EDITORIAL_JS
from src.pipeline.html_styles import EDITORIAL_CSS

_ENTRIES = {1: {"id": 1, "importance_score": 9, "url": "https://example.com/a"}}
_STATS = {"sources": 5, "raw_count": 99, "window_hours": 24}
_PHOTO = {"data_uri": "data:image/webp;base64,AAAA", "width": 16, "height": 9,
          "caption": "资料图：港口", "credit": "Reuters", "alt": "资料图：港口"}
_NOTE = ('<p class="lang-en lang-fallback-note">Translation unavailable for this story. '
         'Switch to Chinese to read the original, or open the source links below.</p>')


def _blocks() -> dict[str, Any]:
    return {
        "deck": "中文导语。", "figures_note": "中文注。",
        "key_figures": [{"num": "4.25", "unit": "%", "label": "利率"}, {"num": "7", "unit": "%", "label": "失业率"}],
        "positions": {"rows": [{"actor": "甲方", "tag": "支持", "summary": "赞成"},
                               {"actor": "乙方", "summary": "反对"}], "core_gap": "中文分歧"},
        "cascade": {"steps": [{"label": "起因", "text": "中文因"}, {"label": "结果", "text": "中文果", "inferred": True}]},
    }


def _blocks_en() -> dict[str, Any]:
    return {
        "deck": "English standfirst.", "figures_note": "English note.",
        "key_figures": [{"num": "4.25", "unit": "%", "label": "Policy rate"},
                        {"num": "7", "unit": "%", "label": "Jobless rate"}],
        "positions": {"title": "", "rows": [{"actor": "Side A", "tag": "For", "summary": "Backs it"},
                                            {"actor": "Side B", "summary": "Opposes it"}], "core_gap": "English divide"},
        "cascade": {"title": "", "steps": [{"label": "Cause", "text": "English cause"},
                                           {"label": "Effect", "text": "English effect", "inferred": True}]},
    }


def _story(code: str, tier: str = "deep", blocks: Any = None) -> dict[str, Any]:
    return {
        "story_code": code, "topic": "headlines", "tier": tier, "headline": f"中文标题{code}",
        "facts_text": f"中文事实{code}。\n\n第二段。", "perspectives_text": "" if tier == "brief" else "中文立场。",
        "community_text": "" if tier == "brief" else "社区里有不少人认为这一变化影响深远。",
        "entry_ids": [1], "upgraded_from_morning": code == "E1", "visual_blocks": blocks or {},
        "links": [("原文1", "https://example.com/a")],
    }


def _translations() -> dict[str, dict[str, Any]]:
    return {
        "E1": {"headline": "English headline one", "facts_text": "English facts.\n\nSecond paragraph.",
               "perspectives_text": "English views.", "community_text": "English community take.",
               "visual_blocks": _blocks_en()},
        "E2": {"headline": "English brief headline", "facts_text": "English brief body."},
    }


def _evening(translations: Any = None, captions: Any = None, stories: Any = None) -> str:
    return render_evening_html(
        run_key="2026-12-16-pm", target_date="2026-12-16",
        stories=stories or [_story("E1", blocks=_blocks()), _story("E2", "brief")],
        entries_by_id=_ENTRIES, funnel_stats=_STATS, font_css="", photos_by_code={"E1": _PHOTO},
        translations_by_code=translations, photo_captions_en=captions)


def _morning(translations: Any = None) -> str:
    sections = [{"topic": "finance", "items": [
        {"story_code": "M1", "headline": "早报一", "brief": "早报正文一。", "entry_ids": [1]},
        {"story_code": "M2", "headline": "早报二", "brief": "早报正文二。", "entry_ids": [1]}]}]
    return render_morning_html(
        run_key="2026-12-16-am", target_date="2026-12-16", sections=sections, stories=[],
        entries_by_id=_ENTRIES, funnel_stats=_STATS, font_css="", translations_by_code=translations)


def _markup(doc: str) -> str:
    """The document without inline CSS/JS, which mention the class names themselves."""
    return re.sub(r"<style>.*?</style>|<script>.*?</script>", "", doc, flags=re.S)


def _pair(zh: str, en: str) -> str:
    return f'<span class="lang-zh">{zh}</span><span class="lang-en">{en}</span>'


class PureChineseCompatTests(unittest.TestCase):
    def test_no_language_markup_without_translations(self) -> None:
        for doc in (_evening(), _evening({}), _morning(), _morning({})):
            markup = _markup(doc)
            for marker in ("btn-lang", "lang-zh", "lang-en", "data-lang", "data-i18n", "data-title-"):
                self.assertNotIn(marker, markup)

    def test_captions_alone_do_not_enable_bilingual(self) -> None:
        self.assertNotIn("lang-en", _markup(_evening(None, {"E1": "File photo: port"})))


class BilingualEveningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.html = _markup(_evening(_translations(), {"E1": "File photo: a port"}))

    def test_toggle_and_document_attributes(self) -> None:
        self.assertIn('id="btn-lang"', self.html)
        self.assertIn('<span class="lang-label">EN</span>', self.html)
        self.assertIn('data-lang="zh" data-title-zh="Intel Hub 深度晚报 · 2026-12-16" '
                      'data-title-en="Intel Hub Evening Dossier · 2026-12-16"', self.html)

    def test_masthead_nav_and_section_chrome(self) -> None:
        for zh, en in (("INTEL HUB · 深度晚报", "INTEL HUB · EVENING DOSSIER"),
                       ("2026 年 12 月 16 日 · 晚报", "16 Dec 2026 · Evening"),
                       ("全球头条", "Global Headlines"), ("1 深度 · 1 简讯", "1 deep · 1 brief"),
                       ("本板块简讯 · 未经联网复核", "Section Briefs · Unverified by Web Search"),
                       ("简讯", "Brief"), ("早报追踪", "Morning Follow-up"), ("来源：", "Sources: ")):
            self.assertIn(_pair(zh, en), self.html)

    def test_prose_is_rendered_in_both_languages(self) -> None:
        self.assertIn(_pair("中文标题E1", "English headline one"), self.html)
        self.assertIn('<div class="lang-en"><div class="prose"><h4 class="prose-kicker">Facts</h4>'
                      "<p>English facts.</p><p>Second paragraph.</p></div></div>", self.html)
        self.assertIn('<h4 class="prose-kicker">Perspectives &amp; Friction</h4><p>English views.</p>', self.html)
        self.assertIn('<h4 class="block-head">Community &amp; Experts</h4>'
                      "<blockquote>English community take.</blockquote>", self.html)
        self.assertIn("<p>English brief body.</p>", self.html)

    def test_visual_blocks_are_rendered_in_both_languages(self) -> None:
        for text in ('<p class="deck">English standfirst.</p>', '<p class="deck">中文导语。</p>',
                     "Policy rate", "利率", "English note.", "中文注。", "Side A", "甲方",
                     "<b>Core Divide</b>", "<b>核心分歧</b>", "Positions", "各方立场",
                     "02 · Inferred · Effect", "02 · 推断 · 结果"):
            self.assertIn(text, self.html)

    def test_timeline_and_proportion_bar(self) -> None:
        timeline = {"timeline": {"items": [{"date": f"{i}日", "text": f"中{i}", "upcoming": i == 3} for i in (1, 2, 3)]}}
        tl_en = {"timeline": {"items": [{"date": f"D{i}", "text": f"en{i}", "upcoming": i == 3} for i in (1, 2, 3)]}}
        bar = {"proportion_bar": {"title": "占比", "segments": [
            {"label": "甲", "value_text": "60%", "value": 60}, {"label": "乙", "value_text": "40%", "value": 40}]}}
        bar_en = {"proportion_bar": {"title": "Share", "segments": [
            {"label": "One", "value_text": "60%", "value": 60}, {"label": "Two", "value_text": "40%", "value": 40}]}}
        for zh_blocks, en_blocks, expected in ((timeline, tl_en, "<time>Upcoming · D3</time>"),
                                               (bar, bar_en, "<h4>Share</h4>")):
            tr = _translations()
            tr["E1"]["visual_blocks"] = en_blocks
            html = _evening(tr, stories=[_story("E1", blocks=zh_blocks)])
            self.assertIn(expected, html)

    def test_photo_caption_and_credit(self) -> None:
        self.assertIn(_pair("资料图：港口", "File photo: a port"), self.html)
        self.assertIn(_pair("图：", "Photo: ") + "Reuters", self.html)
        self.assertIn('data-i18n-alt-en="File photo: a port"', self.html)

    def test_missing_caption_translation_keeps_chinese_caption(self) -> None:
        html = _markup(_evening(_translations(), {}))
        self.assertIn('<figcaption><span class="lang-zh">资料图：港口</span>', html)
        self.assertIn('data-i18n-alt-en="News photo"', html)

    def test_highlights_rail_and_colophon(self) -> None:
        lead = self.html.split('class="brief-lead"', 1)[1].split("</section>", 1)[0]
        self.assertIn(_pair("30 秒速览", "30-second read"), lead)
        self.assertIn(_pair("中文标题E1", "English headline one"), lead)
        rail = self.html.split('class="rail-nav"', 1)[1].split("</aside>", 1)[0]
        self.assertIn(_pair("中文标题E2", "English brief headline"), rail)
        colophon = self.html.split('class="colophon"', 1)[1]
        self.assertIn("Selected 2 stories from 99 items across 5 sources over the past 24h.", colophon)
        self.assertIn("Intel Hub Offline Edition · 2026-12-16-pm", colophon)


class BilingualMorningTests(unittest.TestCase):
    def test_morning_renders_both_languages(self) -> None:
        html = _markup(_morning({"M1": {"headline": "Morning one", "brief": "Morning body one."},
                                 "M2": {"headline": "Morning two", "brief": "Morning body two."}}))
        self.assertIn('id="btn-lang"', html)
        self.assertIn('data-title-en="Intel Hub Morning Brief · 2026-12-16"', html)
        for zh, en in (("INTEL HUB · 晨报速览", "INTEL HUB · MORNING BRIEF"), ("2 条", "2 stories"),
                       ("30 秒速览", "30-second read"), ("金融与宏观", "Finance &amp; Macro"), ("早报一", "Morning one")):
            self.assertIn(_pair(zh, en), html)
        self.assertIn('<div class="lang-en"><div class="prose"><p>Morning body two.</p></div></div>', html)
        self.assertNotIn(_NOTE, html)


class PartialFallbackTests(unittest.TestCase):
    def test_untranslated_story_is_chinese_only(self) -> None:
        tr = _translations()
        del tr["E1"]
        html = _markup(_evening(tr))
        article = html.split('id="story-E1"', 1)[1].split("</article>", 1)[0]
        self.assertIn(_NOTE, article)
        self.assertIn(_NOTE + '<div class="lang-zh"><h3><span class="lang-zh">中文标题E1</span></h3>', article)
        self.assertIn("<p>中文事实E1。</p>", article)
        self.assertIn("<p>中文立场。</p>", article)
        other = html.split('id="story-E2"', 1)[1].split("</article>", 1)[0]
        self.assertNotIn("lang-fallback-note", other)

    def test_untranslated_morning_item(self) -> None:
        html = _markup(_morning({"M1": {"headline": "Morning one", "brief": "Body."}}))
        article = html.split('id="story-M2"', 1)[1].split("</article>", 1)[0]
        self.assertIn(_NOTE, article)
        self.assertIn("<p>早报正文二。</p>", article)


class SubBlockDegradationTests(unittest.TestCase):
    def test_missing_sub_block_renders_once_in_chinese(self) -> None:
        tr = _translations()
        del tr["E1"]["visual_blocks"]["positions"]
        html = _markup(_evening(tr))
        self.assertEqual(html.count("甲方"), 1)
        self.assertNotIn("Side A", html)
        self.assertIn("Policy rate", html)

    def test_list_length_mismatch_from_translator_degrades_only_that_block(self) -> None:
        from src.pipeline.html_translator import TranslatedVisualBlocks, merge_visual_blocks
        raw = _blocks_en()
        for key, list_key in (("positions", "rows"), ("cascade", "steps")):
            for i, item in enumerate(raw[key][list_key]):
                item["idx"] = i
        for i, item in enumerate(raw["key_figures"]):
            item["idx"] = i
        raw["positions"]["rows"].pop()
        tr = _translations()
        with self.assertLogs("src.pipeline.html_translate_guards", "WARNING"):
            tr["E1"]["visual_blocks"] = merge_visual_blocks(
                "E1", _blocks(), TranslatedVisualBlocks.model_validate(raw))
        html = _markup(_evening(tr))
        self.assertIn("甲方", html)
        self.assertNotIn("Side A", html)
        self.assertIn("English effect", html)


class EnglishViewZeroCjkTests(unittest.IsolatedAsyncioTestCase):
    """End to end: translate + render, then read the page the way the English view shows it."""

    _HAN = re.compile(r"[\u4e00-\u9fff]")

    class _LLM:
        async def complete_json(self, **kwargs: Any) -> Any:
            prompt = kwargs["user_prompt"]
            if "超时" in prompt:
                await asyncio.sleep(30)
            codes = re.findall(r'"story_code": "([EM]\d+)"', prompt)
            if codes:
                data: dict[str, Any] = {"items": [
                    {"story_code": c, "headline": f"Headline {c}", "brief": f"Body {c}.", "facts_text": f"Body {c}."}
                    for c in codes]}
            else:
                data = {"headline": "Deep headline", "facts_text": "Deep facts.", "perspectives_text": "Deep views.",
                        "community_text": "Deep community take.", "photo_caption": "A harbour"}
                if "视觉失败" in prompt:
                    data["visual_blocks"] = {"deck": "仍是中文", "positions": {"rows": []}}
                elif "正常" in prompt:
                    data["visual_blocks"] = self._good_blocks()
            return kwargs["schema_cls"].model_validate(data)

        @staticmethod
        def _good_blocks() -> dict[str, Any]:
            en = _blocks_en()
            for key, list_key in (("positions", "rows"), ("cascade", "steps")):
                for i, item in enumerate(en[key][list_key]):
                    item["idx"] = i
            for i, item in enumerate(en["key_figures"]):
                item["idx"] = i
            return en

    @staticmethod
    def _deep(code: str, topic: str, headline: str, links: list[tuple[str, str]]) -> dict[str, Any]:
        return {**_story(code, blocks=_blocks()), "topic": topic, "headline": headline, "links": links,
                "upgraded_from_morning": True}

    def _english_soup(self, doc: str) -> Any:
        soup = BeautifulSoup(doc, "html.parser")
        for node in soup.select(".lang-zh, #btn-lang, script, style"):
            node.decompose()
        return soup.body

    async def _render(self) -> tuple[str, str]:
        docs: dict[str, str] = {}
        archive = SimpleNamespace(write_html=lambda key, doc: docs.setdefault(key, doc))
        common = dict(entries_by_id=_ENTRIES, funnel_stats=_STATS, options=HtmlOptions(embed_fonts=False, bilingual=True),
                      archive=archive, fallback_chunks=[], llm_client=self._LLM())
        ok = [("Reuters", "https://www.reuters.com/a")]
        stories = [
            self._deep("E1", "headlines", "正常翻译篇", ok),
            {**_story("E2", "brief"), "headline": "正常简讯"},
            self._deep("E3", "politics", "财新与图片来源篇", [
                ("原文1", "https://www.caixin.com/a"), ("财新", "https://example.com/b"), ("某中文媒体", "https://example.org/c")]),
            self._deep("E4", "finance", "视觉失败篇", ok),
            self._deep("E5", "tech_ai", "超时篇", ok),
        ]
        photos = {"E1": _PHOTO, "E3": {**_PHOTO, "credit": "新华社"}, "E5": {**_PHOTO, "credit": "中新社"}}
        sections = [
            {"topic": "finance", "items": [{"story_code": "M1", "headline": "正常早报", "brief": "早报正文。", "entry_ids": [1]}]},
            {"topic": "tech_ai", "items": [{"story_code": "M2", "headline": "超时早报", "brief": "早报正文。", "entry_ids": [1]}]},
        ]
        with patch.object(html_translator, "_budget", return_value=0.5), \
             self.assertLogs("src.pipeline", "WARNING"):
            await render_evening_issue(run_key="pm", target_date="2026-12-16", stories=stories,
                                       photos_by_code=photos, **common)
            await render_morning_issue(run_key="am", target_date="2026-12-16", sections=sections,
                                       stories=[], **common)
        return docs["pm"], docs["am"]

    async def test_evening_and_morning_english_view_has_no_chinese(self) -> None:
        evening, morning = await self._render()
        for name, doc in (("evening", evening), ("morning", morning)):
            with self.subTest(edition=name):
                self.assertIn('id="btn-lang"', doc)
                visible = self._english_soup(doc).get_text(" ")
                self.assertEqual(self._HAN.findall(visible), [], visible)

    async def test_each_degradation_path_in_the_english_view(self) -> None:
        evening, morning = await self._render()
        body = self._english_soup(evening)

        def article(code: str) -> str:
            return " ".join(body.select_one(f"#story-{code}").get_text(" ").split())

        self.assertIn("Deep facts.", article("E1"))
        self.assertIn("Policy rate", article("E1"))
        self.assertIn("Body E2.", article("E2"))
        self.assertIn("Caixin", article("E3"))
        self.assertIn("Source", article("E3"))
        self.assertIsNone(body.select_one("#story-E3 .photo-credit"))
        self.assertIn("Deep facts.", article("E4"))
        self.assertIsNone(body.select_one("#story-E4 .figs"))
        self.assertIsNone(body.select_one("#story-E4 .pos-list"))
        self.assertIsNone(body.select_one("#story-E4 .deck"))
        self.assertEqual(
            article("E5"),
            "E05 Translation unavailable for this story. Switch to Chinese to read the original, "
            "or open the source links below. Sources: Reuters /ask E5 ‹ Previous")
        self.assertIsNone(body.select_one("#story-E5 img"))
        self.assertIn("Translation unavailable", self._english_soup(morning).select_one("#story-M2").get_text())

    async def test_chinese_view_still_has_the_originals(self) -> None:
        evening, _ = await self._render()
        soup = BeautifulSoup(evening, "html.parser")
        for node in soup.select(".lang-en, script, style"):
            node.decompose()
        text = soup.body.get_text(" ")
        for original in ("超时篇", "视觉失败篇", "中文导语。", "甲方", "新华社", "财新", "资料图：港口"):
            self.assertIn(original, text)


class EscapingTests(unittest.TestCase):
    def test_every_translated_field_is_escaped(self) -> None:
        evil = '"><script>alert(1)</script>'
        blocks = _blocks_en()
        blocks["deck"] = blocks["figures_note"] = evil
        for figure in blocks["key_figures"]:
            figure["label"] = evil
        blocks["positions"].update(title=evil, core_gap=evil,
                                   rows=[{"actor": evil, "tag": evil, "summary": evil}] * 2)
        blocks["cascade"].update(title=evil, steps=[{"label": evil, "text": evil}] * 2)
        tr = {"E1": {"headline": evil, "facts_text": evil, "perspectives_text": evil,
                     "community_text": evil, "visual_blocks": blocks}}
        html = _markup(_evening(tr, {"E1": evil}))
        self.assertNotIn("<script>alert(1)", html)
        self.assertNotIn('"><script', html)
        self.assertGreater(html.count("&lt;script&gt;alert(1)"), 15)


class HelperAndAssetTests(unittest.TestCase):
    def test_en_formatters(self) -> None:
        self.assertEqual(format_en_masthead_date("2026-12-16", "evening"), "16 Dec 2026 · Evening")
        self.assertEqual(format_en_masthead_date("2026-01-03", "morning"), "3 Jan 2026 · Morning")
        self.assertEqual(format_en_masthead_date("bogus", "morning"), "bogus · Morning")
        self.assertEqual(section_count_en(1), "1 story")
        self.assertEqual(section_count_en(3), "3 stories")

    def test_rail_truncation(self) -> None:
        self.assertEqual(rail_short("一" * 20, False), "一" * 18 + "…")
        self.assertEqual(rail_short("Central bank holds rates steady despite pressure", True),
                         "Central bank holds rates steady…")
        self.assertEqual(rail_short("x" * 40, True), "x" * 32 + "…")

    def test_css_and_js_hooks(self) -> None:
        for marker in (':root[data-lang="zh"] .lang-en', ':root[data-lang="en"] .lang-zh', ".lang-fallback-note"):
            self.assertIn(marker, EDITORIAL_CSS)
        for marker in ("ih_lang_v1", "btn-lang", "document.title", "'Copied'", "'zh-CN'"):
            self.assertIn(marker, EDITORIAL_JS)


if __name__ == "__main__":
    unittest.main()
