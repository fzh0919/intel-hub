"""Offline v0.3.0 tests: visual schemas, HTML renderer, fonts, archive (no network)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.pipeline.html_options import HtmlOptions
from src.common.schemas import EveningStoryDossier
from src.common.visual_schemas import EveningVisualBlocks
from src.pipeline.briefing_html import render_evening_issue, render_morning_issue
from src.pipeline.font_subsetter import FALLBACK_FONT_CSS, build_embedded_font_css
from src.pipeline.telegram_index import render_concise_telegram_chunks
from src.pipeline.html_renderer import (
    format_cn_masthead_date,
    render_evening_html,
    render_morning_html,
)
from src.storage.markdown_archive import MarkdownArchive

_ENTRIES = {1: {"id": 1, "importance_score": 9, "source_type": "rss", "url": "https://example.com/a"}}


def _figure(num: str, label: str = "增幅", **extra: object) -> dict:
    return {"num": num, "label": label, **extra}


def _evening_story(**overrides: object) -> dict:
    story = {
        "story_code": "E1", "topic": "finance", "headline": "英国央行维持利率不变",
        "facts_text": "央行以 7 比 2 的票数维持基准利率。\n市场预期明年开始降息。",
        "perspectives_text": "鸽派认为通胀回落支持降息。\n鹰派担心工资粘性。",
        "community_text": "HN 讨论集中于按揭成本。",
        "entry_ids": [1],
        "visual_blocks": {
            "deck": "核心利率连续第三次按兵不动。",
            "key_figures": [_figure("4.75", "%"), _figure("7", "票", direction="down")],
            "timeline": {"items": [{"date": "9 月", "text": "首次暂停"},
                                   {"date": "11 月", "text": "再次暂停"},
                                   {"date": "12 月", "text": "维持不变", "upcoming": True}]},
        },
    }
    story.update(overrides)
    return story


class TestVisualSchemas(unittest.TestCase):
    def test_per_field_degradation_keeps_valid_blocks(self) -> None:
        blocks = EveningVisualBlocks.model_validate({
            "deck": "首句。",
            # only one item contains an ASCII digit -> whole strip dropped
            "key_figures": [_figure("3.2"), _figure("周四", "时间")],
            # only one valid node -> timeline dropped
            "timeline": {"items": [{"date": "周一", "text": "事件"}]},
            # two valid rows -> positions survives
            "positions": {"rows": [
                {"actor": "央行", "tag": "鹰派", "summary": "维持高利率"},
                {"actor": "市场", "tag": "鸽派", "summary": "押注降息"},
            ]},
            # non-dict entries are dropped; only 2 valid steps remain
            "cascade": {"steps": [{"label": "一", "text": "传导"},
                                  "broken", {"label": "二", "text": "结果", "inferred": True}]},
        })
        self.assertEqual(blocks.key_figures, [])
        self.assertIsNone(blocks.timeline)
        self.assertIsNotNone(blocks.positions)
        self.assertIsNotNone(blocks.cascade)
        assert blocks.cascade is not None and blocks.positions is not None
        self.assertEqual(len(blocks.cascade.steps), 2)
        self.assertTrue(blocks.cascade.steps[1].inferred)
        self.assertEqual(len(blocks.positions.rows), 2)

    def test_story_never_fails_on_garbage_visual_blocks(self) -> None:
        dossier = EveningStoryDossier.model_validate({
            "headline": "标题", "verified_facts": "事实", "perspectives": "立场",
            "visual_blocks": {"deck": 123, "key_figures": "not-a-list",
                              "timeline": {"items": "bad"}, "positions": {"rows": []}},
        })
        self.assertIsNotNone(dossier.visual_blocks)
        assert dossier.visual_blocks is not None
        self.assertEqual(dossier.visual_blocks.deck, "")
        self.assertEqual(dossier.visual_blocks.key_figures, [])
        self.assertIsNone(dossier.visual_blocks.timeline)


class TestRendererSafety(unittest.TestCase):
    def _hostile_story(self) -> dict:
        script = "<script>alert(1)</script>"
        return _evening_story(
            headline=f"{script} 标题",
            facts_text=f"{script} 事实",
            perspectives_text=f"{script} 立场",
            community_text=f"{script} 社区声音足够长以通过长度过滤。",
            web_sources=[{"label": script, "url": "javascript:alert(1)"},
                         {"label": "正常来源", "url": "https://example.com/ok"}],
            visual_blocks={
                "deck": f"{script} 导语",
                "key_figures": [_figure(f"{script}9"), _figure(f"{script}8")],
                "positions": {"title": f"{script} 各方", "rows": [
                    {"actor": f"{script}甲", "tag": script, "summary": f"{script}摘要"},
                    {"actor": f"{script}乙", "tag": script, "summary": f"{script}摘要"},
                ], "core_gap": script},
                "timeline": {"title": script, "items": [
                    {"date": f"{script}1", "text": f"{script}节点一"},
                    {"date": f"{script}2", "text": f"{script}节点二"},
                    {"date": f"{script}3", "text": f"{script}节点三"},
                ]},
            },
        )

    def test_xss_payloads_are_escaped_or_dropped(self) -> None:
        html = render_evening_html(run_key="2026-12-07-pm", target_date="2026-12-07",
                                   stories=[self._hostile_story()], entries_by_id=_ENTRIES,
                                   funnel_stats=None, font_css=FALLBACK_FONT_CSS)
        self.assertNotIn("<script>alert(1)", html)
        self.assertNotIn("javascript:", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        # the safe link still renders, the javascript: one is dropped
        self.assertIn('href="https://example.com/ok"', html)

    def test_primary_graphic_quota_and_proportion_xss(self) -> None:
        story = _evening_story(visual_blocks={
            "proportion_bar": {"title": "<script>alert(1)</script>占比", "segments": [
                {"label": "<b>甲</b>", "value_text": "60%", "value": 60},
                {"label": "乙", "value_text": "40%", "value": 40, "style": "hatch"},
            ], "threshold_pct": 50, "threshold_label": "半数"},
            "cascade": {"steps": [{"label": "<script>alert(1)</script>链一", "text": "<script>alert(1)</script>链一"},
                                  {"label": "二", "text": "链二"}]},
            "timeline": {"items": [{"date": "1", "text": "节点一"},
                                   {"date": "2", "text": "节点二"},
                                   {"date": "3", "text": "节点三"}]},
        })
        html = render_evening_html(run_key="2026-12-07-pm", target_date="2026-12-07",
                                   stories=[story], entries_by_id=_ENTRIES,
                                   funnel_stats=None, font_css=FALLBACK_FONT_CSS)
        self.assertEqual(html.count('class="ed-fig"'), 1)
        self.assertNotIn('<ol class="cas-list">', html)
        self.assertNotIn('<ol class="tl-list">', html)
        self.assertNotIn("<script>alert(1)", html)

        cascade_only = _evening_story(visual_blocks={"cascade": {"steps": [
            {"label": "<script>alert(1)</script>链一", "text": "<script>alert(1)</script>链一"},
            {"label": "二", "text": "链二", "inferred": True}]}})
        html = render_evening_html(run_key="2026-12-07-pm", target_date="2026-12-07",
                                   stories=[cascade_only], entries_by_id=_ENTRIES,
                                   funnel_stats=None, font_css=FALLBACK_FONT_CSS)
        self.assertIn('<ol class="cas-list">', html)
        self.assertNotIn("<script>alert(1)", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)


class TestRenderedInvariants(unittest.TestCase):
    def _html(self) -> str:
        return render_evening_html(
            run_key="2026-12-07-pm", target_date="2026-12-07",
            stories=[_evening_story(community_text="暂无显著社区讨论或独立分析师评论。"),
                     _evening_story(story_code="E2", topic="tech_ai",
                                    headline="AI 芯片出口新规", community_text="")],
            entries_by_id=_ENTRIES, funnel_stats={"sources": 12, "raw_count": 300,
                                                 "window_hours": 24, "selected_count": 2},
            font_css=FALLBACK_FONT_CSS)

    def test_zero_external_resources_and_defaults(self) -> None:
        html = self._html()
        for forbidden in ('src="http', "<link", "@import", "url(http", "radar", "cdn."):
            self.assertNotIn(forbidden, html)
        self.assertNotIn('data-theme="', html.split("<style>")[0])  # follows the system until the reader picks one
        self.assertIn('data-accent="oxblood"', html)
        self.assertIn('data-font="sm"', html)
        self.assertIn("2026 年 12 月 7 日 · 晚报", html)
        self.assertIn("<script>", html)  # inline editor JS only, no src attribute
        self.assertNotIn("<script src", html)

    def test_empty_community_omitted_and_funnel_colophon(self) -> None:
        html = self._html()
        self.assertNotIn("社区与专家声音", html)
        self.assertNotIn("本期暂无讨论", html)
        self.assertIn("本期自 12 个信源、过去 24 小时 300 条抓取中精选 2 篇。", html)
        self.assertNotIn("今晚主事", render_evening_html(
            run_key="2026-12-07-pm", target_date="2026-12-07", stories=[],
            entries_by_id={}, funnel_stats=None, font_css=FALLBACK_FONT_CSS))

    def test_masthead_and_concise_chunks(self) -> None:
        self.assertEqual(format_cn_masthead_date("2026-12-08", "morning"), "2026 年 12 月 8 日 · 晨报")
        chunks = render_concise_telegram_chunks(edition="evening", target_date="2026-12-07",
                                                stories=[_evening_story()])
        self.assertEqual(len(chunks), 1)
        self.assertIn("深度晚报", chunks[0])
        self.assertIn("<code>[E1]</code>", chunks[0])
        self.assertIn("📎", chunks[0])


class TestFontFallback(unittest.IsolatedAsyncioTestCase):
    async def test_missing_fonts_warns_and_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, \
                patch("src.pipeline.font_subsetter.subset", object()), \
                patch("src.pipeline.font_subsetter.TTFont", object()):
            for fonts_dir in (Path(tmp) / "absent", Path(tmp)):
                if fonts_dir.exists():
                    self.assertEqual(list(fonts_dir.iterdir()), [])
                with self.assertLogs("src.pipeline.font_subsetter", level="WARNING") as logs:
                    css, meta = await build_embedded_font_css(
                        "中文标题", "正文", fonts_dir=fonts_dir, enabled=True)
                self.assertTrue(logs.output)
                self.assertFalse(meta["embedded"])
                self.assertIn("--font-display", css)
                self.assertIn("--font-body", css)
                self.assertEqual(css, FALLBACK_FONT_CSS)


class TestMarkdownArchive(unittest.TestCase):
    def test_write_html_atomic_and_invalid_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = MarkdownArchive(Path(tmp) / "archives")
            path = archive.write_html("2026-12-07-pm", "<!DOCTYPE html><p>ok</p>")
            self.assertEqual(path, Path(tmp) / "archives" / "html" / "2026-12-07-pm.html")
            self.assertEqual(path.read_text(encoding="utf-8"), "<!DOCTYPE html><p>ok</p>")
            self.assertEqual(
                [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")], [])
            with self.assertRaises(ValueError):
                archive.write_html("bad key!", "<html>")


class TestEndToEndSmoke(unittest.IsolatedAsyncioTestCase):
    async def test_render_morning_and_evening_files_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = MarkdownArchive(Path(tmp) / "archives")
            item = {"story_code": "M1", "headline": "隔夜要闻", "brief": "英央行按兵不动。",
                    "entry_ids": [1]}
            sections = [{"topic": "finance", "overview": "隔夜市场综述。", "items": [item]}]
            chunks, morning = await render_morning_issue(
                run_key="2026-12-08-am", target_date="2026-12-08", sections=sections,
                stories=[{**item, "topic": "finance"}], entries_by_id=_ENTRIES,
                funnel_stats=None, options=HtmlOptions(embed_fonts=False, bilingual=False), archive=archive, fallback_chunks=["<b>fallback</b>"])
            self.assertTrue(chunks and "<code>[M1]</code>" in chunks[0])
            self.assertIsNotNone(morning)
            assert morning is not None and morning.is_file()
            self.assertIn("2026 年 12 月 8 日 · 晨报", morning.read_text(encoding="utf-8"))

            chunks, evening = await render_evening_issue(
                run_key="2026-12-07-pm", target_date="2026-12-07",
                stories=[_evening_story()], entries_by_id=_ENTRIES, funnel_stats=None,
                options=HtmlOptions(embed_fonts=False, bilingual=False), archive=archive, fallback_chunks=["<b>f</b>"])
            self.assertTrue(chunks and "<code>[E1]</code>" in chunks[0])
            self.assertIsNotNone(evening)
            assert evening is not None and evening.is_file()
            html = evening.read_text(encoding="utf-8")
            self.assertTrue(html.startswith("<!DOCTYPE html>"))
            self.assertNotIn("src=\"http", html)
            self.assertIn('<details class="more">', html)

    def test_prompt_schema_contract_and_visual_blocks_round_trip(self) -> None:
        from src.common.schemas import EveningStoryDossier, EveningStoryPlanItem
        from src.pipeline.briefing_prompts import build_story_dossier_prompts
        plan_item = EveningStoryPlanItem(story_code="E1", topic="finance", headline_hint="测试", angle="角度", entry_ids=[1])
        _sys, user = build_story_dossier_prompts(
            uk_date="2026-12-08", plan_item=plan_item, local_entries=[], enriched={})
        for key in ('"positions": {"title"', '"items": [{"date"', '"steps": [{"label"', '"value_text"'):
            self.assertIn(key, _sys)
        payload = {
            "headline": "测试", "verified_facts": "事实段落。", "perspectives": "观点段落。",
            "community_and_experts": "暂无显著社区讨论或独立分析师评论。",
            "key_source_urls": [],
            "visual_blocks": {
                "deck": "核心一句话。", "figures_note": "口径说明",
                "key_figures": [{"num": "4.2%", "unit": None, "label": "利率", "direction": "up"},
                                {"num": "12", "unit": "家", "label": "机构", "direction": "neutral"}],
                "positions": {"title": "各方立场", "rows": [
                    {"actor": "央行", "tag": "鹰派", "summary": "维持高利率"},
                    {"actor": "市场", "tag": "鸽派", "summary": "押注降息"}], "core_gap": None},
                "proportion_bar": {"title": "投票比例", "subtitle": None, "source": None,
                                   "threshold_pct": 50, "threshold_label": "半数",
                                   "segments": [{"label": "赞成", "value_text": "60%", "value": 60, "style": "solid"},
                                                {"label": "反对", "value_text": "40%", "value": 40, "style": "muted"}]},
                "timeline": {"title": "事件脉络", "items": [
                    {"date": "12-01", "text": "节点一", "upcoming": False},
                    {"date": "12-05", "text": "节点二", "upcoming": False},
                    {"date": "12-15", "text": "节点三", "upcoming": True}]},
                "cascade": {"title": "传导路径", "steps": [
                    {"label": "直接", "text": "成本上升", "inferred": False},
                    {"label": "二阶", "text": "盈利承压", "inferred": True}]},
            },
        }
        dossier = EveningStoryDossier.model_validate(payload)
        self.assertIsNotNone(dossier.visual_blocks)
        assert dossier.visual_blocks is not None
        self.assertIsNotNone(dossier.visual_blocks.timeline)
        self.assertIsNotNone(dossier.visual_blocks.cascade)
        html = render_evening_html(
            run_key="2026-12-08-pm", target_date="2026-12-08",
            stories=[{"story_code": "E1", "topic": "finance", "headline": "测试",
                      "facts_text": dossier.verified_facts, "perspectives_text": dossier.perspectives,
                      "community_text": dossier.community_and_experts, "visual_blocks": dossier.visual_blocks}],
            entries_by_id={}, funnel_stats=None, font_css="")
        for marker in ("核心一句话", "4.2%", "各方立场", "投票比例"):
            self.assertIn(marker, html)

    def test_visual_schemas_reject_empty_and_inf(self) -> None:
        from pydantic import ValidationError
        from src.common.visual_schemas import KeyFigureItem, ProportionSegment
        with self.assertRaises(ValidationError):
            KeyFigureItem.model_validate({"num": "0", "label": "   "})
        with self.assertRaises(ValidationError):
            ProportionSegment.model_validate({"label": "A", "value_text": "10%", "value": float("inf")})
        fig = KeyFigureItem.model_validate({"num": "10", "label": "指标", "direction": "invalid"})
        self.assertEqual(fig.direction, "neutral")

    def test_morning_concise_chunks_use_m1(self) -> None:
        chunks = render_concise_telegram_chunks(
            edition="morning", target_date="2026-12-08",
            stories=[{"story_code": "M1", "topic": "headlines", "headline": "早报头条"}])
        joined = "\n".join(chunks)
        self.assertIn("M1 加上你的问题", joined)
        self.assertNotIn("/ask E1", joined)

    def test_font_subsetter_splits_display_and_body_charsets(self) -> None:
        import asyncio
        from unittest.mock import patch
        from src.pipeline import font_subsetter
        from src.pipeline.briefing_html import evening_text_blob
        seen: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            for name in (font_subsetter.DISPLAY_FONT, font_subsetter.BODY_FONT):
                (Path(tmp) / name).write_bytes(b"ttf")
            with patch.object(font_subsetter, "subset", object()), \
                 patch.object(font_subsetter, "TTFont", object()), \
                 patch.object(font_subsetter, "_subset_woff2", side_effect=lambda _b, cs: seen.append(cs) or b"w"):
                disp, body = evening_text_blob(
                    [{"headline": "标题甲", "facts_text": "正文乙", "perspectives_text": "", "community_text": "",
                      "visual_blocks": {"deck": "导语丙", "key_figures": [{"num": "99亿"}],
                                        "proportion_bar": {"title": "占比丁", "segments": [{"value_text": "7成"}]}}}],
                    target_date="2026-12-08")
                _css, meta = asyncio.run(font_subsetter.build_embedded_font_css(disp, body, fonts_dir=Path(tmp)))
        self.assertTrue(meta["embedded"])
        self.assertIn("IHBodySerif", _css)
        self.assertIn("font-weight:700", _css)
        self.assertIn("Noto Serif CJK SC", _css)
        self.assertNotIn("IHBodyKai", _css)
        self.assertEqual(len(seen), 2)
        self.assertNotIn("乙", seen[0])
        for ch in ("宏", "互", "丁", "亿", "成"):
            self.assertIn(ch, seen[0])
        for ch in ("乙", "丙"):
            self.assertIn(ch, seen[1])

    def test_visual_blob_handles_pydantic_model_instance(self) -> None:
        from src.pipeline.briefing_html import evening_text_blob
        vb = EveningVisualBlocks.model_validate({
            "deck": "霍尔木兹海峡风险上升。",
            "key_figures": [{"num": "104美元", "label": "油价"}, {"num": "21%", "label": "份额"}],
            "proportion_bar": {"title": "航道占比", "segments": [
                {"label": "受影响", "value_text": "两成", "value": 20},
                {"label": "其他", "value_text": "八成", "value": 80}]},
        })
        disp, body = evening_text_blob(
            [{"headline": "油价大涨", "facts_text": "事实。", "perspectives_text": "",
              "community_text": "", "visual_blocks": vb}],
            target_date="2026-12-08")
        for ch in ("美", "航", "两", "八"):
            self.assertIn(ch, disp)
        for ch in ("霍", "木", "兹", "峡"):
            self.assertIn(ch, body)

    def test_source_publisher_names_and_minimal_masthead_without_sec_deck(self) -> None:
        from src.pipeline.html_blocks import source_label_from_url
        self.assertEqual(source_label_from_url("https://www.bbc.co.uk/news/world-123", "来源"), "BBC")
        self.assertEqual(source_label_from_url("https://www.ft.com/content/abc", "原文1"), "FT")
        self.assertEqual(source_label_from_url("https://news.ycombinator.com/item?id=1", "讨论1"), "Hacker News")
        self.assertEqual(source_label_from_url("https://www.unknown-press.org/a", "来源"), "unknown-press.org")
        html = render_morning_html(
            run_key="2026-12-08-am", target_date="2026-12-08",
            sections=[{"topic": "headlines", "overview": "不应渲染的板块概览文字", "items": [
                {"story_code": "M1", "headline": "要闻", "brief": "内容。",
                 "web_sources": [
                     {"label": "来源", "url": "https://www.bbc.co.uk/news/1"},
                     {"label": "来源", "url": "https://www.ft.com/content/2"}],
                 "entry_ids": [1]}]}],
            stories=[], entries_by_id=_ENTRIES, funnel_stats=None, font_css="")
        self.assertIn('<div class="mast-sub"><span>07:15 UK</span></div>', html)
        self.assertNotIn("离线单文件 · 无外部依赖", html)
        self.assertNotIn("条隔夜要闻", html)
        self.assertNotIn("sec-deck", html)
        self.assertNotIn("不应渲染的板块概览文字", html)
        self.assertIn(">BBC</a>", html)
        self.assertIn(">FT</a>", html)
        self.assertNotIn(">来源</a>", html)


if __name__ == "__main__":
    unittest.main()
