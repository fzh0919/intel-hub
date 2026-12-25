"""Offline tests for v0.5.0 briefing rendering: follow-ups, major turns, empty morning sections."""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import Any

from src.pipeline.briefing_html import (
    evening_text_blob, format_follow_up_line, format_prior_label, morning_text_blob,
)
from src.pipeline.telegram_index import render_concise_telegram_chunks
from src.pipeline.html_renderer import (
    render_evening_html, render_morning_html,
)

_ENTRIES = {
    1: {"id": 1, "importance_score": 10, "source_type": "rss", "url": "https://example.com/1"},
    2: {"id": 2, "importance_score": 5, "source_type": "rss", "url": "https://example.com/2"},
}


def _pair(zh: str, en: str) -> str:
    return f'<span class="lang-zh">{zh}</span><span class="lang-en">{en}</span>'


def _markup(doc: str) -> str:
    return re.sub(r"<style>.*?</style>|<script>.*?</script>", "", doc, flags=re.S)


def _morning_section(topic: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    return {"topic": topic, "overview": "", "items": items}


def _morning(translations: Any = None, sections: Any = None, stories: Any = None) -> str:
    return render_morning_html(
        run_key="2026-12-19-am", target_date="2026-12-19",
        sections=sections if sections is not None else [],
        stories=stories if stories is not None else [],
        entries_by_id=_ENTRIES, funnel_stats=None, font_css="", translations_by_code=translations)


def _evening(stories: list[dict[str, Any]], translations: Any = None) -> str:
    return render_evening_html(
        run_key="2026-12-19-pm", target_date="2026-12-19", stories=stories,
        entries_by_id=_ENTRIES, funnel_stats=None, font_css="", translations_by_code=translations)


def _morning_item(code: str, *, follow_up_of: str = "", major_turn: bool = False,
                  headline: str = "早晨标题", brief: str = "示例增量。", entry: int = 2) -> dict[str, Any]:
    return {"story_code": code, "topic": "finance", "headline": headline, "brief": brief,
            "entry_ids": [entry], "follow_up_of": follow_up_of, "major_turn": major_turn}


def _evening_story(code: str, *, tier: str = "deep", follow_up_of: str = "", major_turn: bool = False,
                   headline: str = "晚报标题", facts_text: str = "示例增量。", entry: int = 2) -> dict[str, Any]:
    return {"story_code": code, "topic": "finance", "tier": tier, "headline": headline,
            "facts_text": facts_text, "perspectives_text": "", "community_text": "",
            "entry_ids": [entry], "visual_blocks": {}, "follow_up_of": follow_up_of,
            "major_turn": major_turn}


class PriorAndLineHelperTests(unittest.TestCase):
    def test_format_prior_label_am_pm_and_invalid(self) -> None:
        self.assertEqual(format_prior_label("2026-12-18-pm:E6"), "12-18 晚 E6")
        self.assertEqual(format_prior_label("2026-12-18-am:M2"), "12-18 早 M2")
        self.assertEqual(format_prior_label(" 2026-01-03-pm:e7 "), "01-03 晚 E7")
        for bad in ("", "   ", "bad", "2026-12-18-xx:E6", "2026-02-30-pm:E6",
                    "2026-12-18-pm", "2026-12-18-pm:E6:extra", None):
            self.assertEqual(format_prior_label(bad), "")  # type: ignore[arg-type]

    def test_format_follow_up_line_plain_and_html_escaping(self) -> None:
        story = {"story_code": "M7", "brief": "新事实 <tag> & 细节", "facts_text": "备选事实。",
                 "headline": "标题", "follow_up_of": "2026-12-18-pm:E6"}
        self.assertEqual(
            format_follow_up_line(story, html=False),
            "↻ 跟进 [M7] 新事实 <tag> & 细节 · 前情 12-18 晚 E6")
        self.assertEqual(
            format_follow_up_line(story, html=True),
            "↻ 跟进 [M7] 新事实 &lt;tag&gt; &amp; 细节 · 前情 12-18 晚 E6")
        self.assertNotIn("<tag>", format_follow_up_line(story, html=True))

        hostile = {"story_code": "<b>M7</b>", "brief": "增量 & 详情", "follow_up_of": "2026-12-18-pm:E6"}
        self.assertEqual(
            format_follow_up_line(hostile, html=True),
            "↻ 跟进 [&lt;B&gt;M7&lt;/B&gt;] 增量 &amp; 详情 · 前情 12-18 晚 E6")

    def test_format_follow_up_line_fallbacks_and_missing_prior(self) -> None:
        facts = {"story_code": "e3", "facts_text": "晚间增量。", "follow_up_of": "bad"}
        self.assertEqual(format_follow_up_line(facts, html=False), "↻ 跟进 [E3] 晚间增量。")
        headline = {"story_code": "M1", "headline": "兜底标题", "follow_up_of": "2026-12-18-am:M2"}
        self.assertEqual(
            format_follow_up_line(headline, html=False),
            "↻ 跟进 [M1] 兜底标题 · 前情 12-18 早 M2")
        self.assertEqual(format_follow_up_line({}, html=False), "↻ 跟进")  # type: ignore[arg-type]


class FollowUpRenderingTests(unittest.TestCase):
    def test_morning_one_line_follow_up(self) -> None:
        item = _morning_item("M7", follow_up_of="2026-12-18-pm:E6", brief="新事实增量。")
        html = _markup(_morning(sections=[_morning_section("finance", [item])]))
        self.assertIn('<article class="story follow-up-story" id="story-M7">', html)
        self.assertIn("↻ 跟进", html)
        self.assertIn("[M7]", html)
        self.assertIn("新事实增量。", html)
        self.assertIn("· 前情 12-18 晚 E6", html)
        self.assertNotIn("跟进 · 重大进展", html)
        article = html.split('id="story-M7"', 1)[1].split("</article>", 1)[0]
        self.assertNotIn("<h3>", article)
        self.assertIn('/ask M7', article)

    def test_evening_one_line_follow_up_uses_facts_text(self) -> None:
        story = _evening_story("E3", tier="brief", follow_up_of="2026-12-18-am:M2",
                               facts_text="隔夜新事实。", headline="不应作为正文的标题")
        html = _markup(_evening([story]))
        self.assertIn('<article class="story follow-up-story" id="story-E3">', html)
        self.assertIn("↻ 跟进", html)
        self.assertIn("[E3]", html)
        self.assertIn("隔夜新事实。", html)
        self.assertIn("前情 12-18 早 M2", html)
        article = html.split('id="story-E3"', 1)[1].split("</article>", 1)[0]
        self.assertNotIn("<h3>", article)
        self.assertNotIn("不应作为正文的标题", article)

    def test_bilingual_one_line_follow_ups(self) -> None:
        morning = _morning(
            translations={"M7": {"headline": "Prior headline", "brief": "English increment."}},
            sections=[_morning_section("finance", [
                _morning_item("M7", follow_up_of="2026-12-18-pm:E6", brief="中文增量。")])])
        self.assertIn(_pair("↻ 跟进", "↻ Follow-up"), morning)
        self.assertIn(_pair("前情 12-18 晚 E6", "Prior 12-18 pm E6"), morning)
        self.assertIn(_pair("中文增量。", "English increment."), morning)

        evening = _evening(
            [_evening_story("E3", tier="brief", follow_up_of="2026-12-18-am:M2", facts_text="中文增量。")],
            translations={"E3": {"headline": "English brief", "facts_text": "English evening increment."}})
        self.assertIn(_pair("↻ 跟进", "↻ Follow-up"), evening)
        self.assertIn(_pair("前情 12-18 早 M2", "Prior 12-18 am M2"), evening)
        self.assertIn(_pair("中文增量。", "English evening increment."), evening)

    def test_major_turn_tag_and_prior_reference(self) -> None:
        item = _morning_item("M4", follow_up_of="2026-12-18-pm:E6", major_turn=True,
                             headline="重大进展标题", brief="完整正文。")
        html = _markup(_morning(
            translations={"M4": {"headline": "Major headline", "brief": "Full body."}},
            sections=[_morning_section("finance", [item])]))
        self.assertIn('<article class="story morning-story" id="story-M4">', html)
        self.assertIn("<h3>", html)
        self.assertIn("重大进展标题", html)
        self.assertIn("完整正文。", html)
        self.assertIn(_pair("跟进 · 重大进展", "Follow-up · Major development"), html)
        self.assertIn(_pair("前情 12-18 晚 E6", "Prior 12-18 pm E6"), html)
        self.assertNotIn("follow-up-story", html)
        article = html.split('id="story-M4"', 1)[1].split("</article>", 1)[0]
        self.assertIn("完整正文。", article)

    def test_evening_major_turn_stays_deep_and_kept_in_highlights(self) -> None:
        story = _evening_story("E2", tier="deep", follow_up_of="2026-12-18-am:M2",
                               major_turn=True, headline="深读重大进展", facts_text="重大事实正文。",
                               entry=1)
        html = _markup(_evening([story]))
        lead = html.split('class="brief-lead"', 1)[1].split("</section>", 1)[0]
        self.assertIn("深读重大进展", lead)
        self.assertIn("跟进 · 重大进展", html)
        self.assertIn("前情 12-18 早 M2", html)
        self.assertIn("<h3>深读重大进展</h3>", html)
        self.assertIn("事实", html)


class OrderingAndHighlightsTests(unittest.TestCase):
    def test_morning_ordinary_follow_ups_sorted_to_section_end(self) -> None:
        items = [
            _morning_item("M1", headline="普通一", brief="正文一。"),
            _morning_item("M2", follow_up_of="2026-12-18-pm:E6", headline="跟进二", brief="增量。"),
            _morning_item("M3", headline="普通三", brief="正文三。"),
        ]
        html = _markup(_morning(sections=[_morning_section("finance", items)]))
        section = html.split('id="sec-finance"', 1)[1].split("</section>", 1)[0]
        self.assertLess(section.index('id="story-M1"'), section.index('id="story-M3"'))
        self.assertLess(section.index('id="story-M3"'), section.index('id="story-M2"'))
        self.assertIn("3 条", section)
        rail = html.split('class="rail-nav"', 1)[1].split("</aside>", 1)[0]
        self.assertLess(rail.index("#story-M1"), rail.index("#story-M3"))
        self.assertLess(rail.index("#story-M3"), rail.index("#story-M2"))
        nav = html.split('class="jump-line"', 1)[1].split("</nav>", 1)[0]
        self.assertIn('<span class="j-cnt">3</span>', nav)

    def test_evening_ordinary_follow_ups_sorted_to_section_end_and_counts(self) -> None:
        stories = [
            _evening_story("E1", headline="晚报一", facts_text="正文一。"),
            _evening_story("E2", tier="brief", follow_up_of="2026-12-18-am:M2",
                           headline="晚报跟进", facts_text="增量。"),
            _evening_story("E3", headline="晚报三", facts_text="正文三。"),
        ]
        html = _markup(_evening(stories))
        section = html.split('id="sec-finance"', 1)[1].split("</section>", 1)[0]
        self.assertLess(section.index('id="story-E1"'), section.index('id="story-E3"'))
        self.assertLess(section.index('id="story-E3"'), section.index('id="story-E2"'))
        self.assertIn("2 深度 · 1 简讯", section)
        nav = html.split('class="jump-line"', 1)[1].split("</nav>", 1)[0]
        self.assertIn('<span class="j-cnt">3</span>', nav)

    def test_morning_highlights_exclude_ordinary_follow_ups(self) -> None:
        items = [
            _morning_item("M1", follow_up_of="2026-12-18-pm:E6", headline="高优先跟进",
                          brief="增量。", entry=1),
            _morning_item("M2", headline="普通要闻", brief="正文。", entry=2),
        ]
        html = _markup(_morning(sections=[_morning_section("finance", items)]))
        lead = html.split('class="brief-lead"', 1)[1].split("</section>", 1)[0]
        self.assertIn("30 秒速览", lead)
        self.assertIn("普通要闻", lead)
        self.assertNotIn("高优先跟进", lead)
        self.assertNotIn("#story-M1", lead)

        only_follow_up = _morning(sections=[_morning_section("finance", [items[0]])])
        self.assertNotIn("30 秒速览", _markup(only_follow_up))


class EmptyMorningSectionTests(unittest.TestCase):
    def test_empty_morning_topic_renders_message(self) -> None:
        sections = [
            _morning_section("finance", [_morning_item("M1", headline="金融要闻", brief="正文。")]),
            _morning_section("tech_ai", []),
        ]
        html = _markup(_morning(
            translations={"M1": {"headline": "Finance headline", "brief": "Body."}}, sections=sections))
        empty_sec = html.split('id="sec-tech_ai"', 1)[1].split("</section>", 1)[0]
        self.assertIn("0 条", empty_sec)
        self.assertIn('<p class="empty-topic">' + _pair("暂无隔夜新增", "No new overnight updates") + "</p>",
                      empty_sec)
        self.assertNotIn("暂无隔夜新增", html.split('id="sec-finance"', 1)[1].split("</section>", 1)[0])

    def test_morning_concise_chunks_show_empty_topics_but_evening_does_not(self) -> None:
        story = {"story_code": "M1", "topic": "finance", "headline": "金融要闻"}
        joined = "\n".join(render_concise_telegram_chunks(
            edition="morning", target_date="2026-12-19", stories=[story]))
        self.assertIn("【金融与宏观】", joined)
        self.assertIn("• <code>[M1]</code> 金融要闻", joined)
        self.assertEqual(joined.count("暂无隔夜新增"), 3)
        for label in ("全球头条", "美英欧中政治", "AI 与互联网"):
            self.assertIn(f"<b>【{label}】</b>\n暂无隔夜新增", joined)

        evening = "\n".join(render_concise_telegram_chunks(
            edition="evening", target_date="2026-12-19",
            stories=[{"story_code": "E1", "topic": "finance", "headline": "金融晚报"}]))
        self.assertNotIn("暂无隔夜新增", evening)
        self.assertNotIn("全球头条", evening)

    def test_all_empty_morning_does_not_degrade(self) -> None:
        sections = [_morning_section(topic, []) for topic in
                    ("headlines", "politics", "finance", "tech_ai")]
        html = _morning(sections=sections)
        markup = _markup(html)
        self.assertIn("<!DOCTYPE html>", html)
        self.assertEqual(markup.count("暂无隔夜新增"), 4)
        self.assertNotIn("30 秒速览", markup)
        self.assertNotIn("lead-list", markup)
        self.assertNotIn('id="story-', markup)
        for topic in ("headlines", "politics", "finance", "tech_ai"):
            self.assertIn(f'id="sec-{topic}"', markup)
        nav = markup.split('class="jump-line"', 1)[1].split("</nav>", 1)[0]
        self.assertEqual(nav.count('<span class="j-cnt">0</span>'), 4)
        self.assertIn("本期精选 0 篇", markup)

        no_sections = _morning(sections=[], stories=[])
        self.assertIn("<!DOCTYPE html>", no_sections)
        self.assertNotIn("30 秒速览", _markup(no_sections))

        chunks = render_concise_telegram_chunks(
            edition="morning", target_date="2026-12-19", stories=[])
        joined = "\n".join(chunks)
        self.assertEqual(joined.count("暂无隔夜新增"), 4)
        self.assertIn("晨报速览", joined)


class FontSubsetAndImportTests(unittest.TestCase):
    def test_font_blobs_include_new_ui_strings(self) -> None:
        morning_disp, morning_body = morning_text_blob(
            [_morning_section("finance", [_morning_item("M1")])], target_date="2026-12-19")
        evening_disp, evening_body = evening_text_blob(
            [_evening_story("E1")], target_date="2026-12-19")
        for text in ("跟进", "重大进展", "前情", "暂无隔夜新增", "早", "晚"):
            self.assertIn(text, morning_disp)
            self.assertIn(text, evening_disp)
            self.assertIn(text, morning_body)
            self.assertIn(text, evening_body)

    def test_html_blocks_does_not_import_html_i18n(self) -> None:
        source = (Path(__file__).resolve().parents[1] / "src" / "pipeline" / "html_blocks.py").read_text(
            encoding="utf-8")
        self.assertIsNone(re.search(r"(?m)^\s*(?:from|import)\s+.*html_i18n", source))
        self.assertNotIn("html_i18n", source)


if __name__ == "__main__":
    unittest.main()
