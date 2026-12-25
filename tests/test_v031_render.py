"""Offline v0.3.1 tests: evening deep/brief split rendering, brief condensation, photo alignment."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from src.common.schemas import (
    BriefStorySummary, EveningSelectionPlan, EveningStoryDossier, EveningStoryPlanItem,
)
from src.pipeline.briefing_prompts import build_brief_story_prompts
from src.pipeline.digest_synthesizer import run_daily_digest
from src.pipeline.evening_briefs import brief_one, run_briefs
from src.pipeline.telegram_index import render_concise_telegram_chunks
from src.pipeline.html_renderer import render_evening_html, render_morning_html
from src.pipeline.html_styles import EDITORIAL_CSS
from src.pipeline.llm_client import TransientLLMError
from src.pipeline.photo_curator import select_photo_target_codes

NOW_MS = 1_765_267_200_000
_ENTRIES = {
    i: {"id": i, "importance_score": s, "source_type": "rss", "url": f"https://example.com/{i}"}
    for i, s in ((1, 10), (2, 5), (3, 8), (4, 6), (7, 10))
}


def _deep(code: str = "E1", topic: str = "headlines", headline: str = "深度标题", entry: int = 1) -> dict[str, Any]:
    return {
        "story_code": code, "topic": topic, "tier": "deep", "headline": headline,
        "facts_text": "深度事实正文，含具体数字 42。", "perspectives_text": "立场层。",
        "community_text": "", "entry_ids": [entry], "visual_blocks": {},
        "links": [("原文1", f"https://example.com/{entry}")],
        "web_sources": [{"label": "原文1", "url": f"https://example.com/{entry}"}],
    }


def _brief(code: str = "E7", topic: str = "headlines", headline: str = "简讯标题", entry: int = 7) -> dict[str, Any]:
    return {
        "story_code": code, "topic": topic, "tier": "brief", "headline": headline,
        "facts_text": "简讯正文一句。", "perspectives_text": "", "community_text": "",
        "entry_ids": [entry], "visual_blocks": {},
        "links": [("原文1", f"https://example.com/{entry}")],
        "web_sources": [{"label": "原文1", "url": f"https://example.com/{entry}"}],
    }


def _evening(stories: list[dict[str, Any]]) -> str:
    return render_evening_html(
        run_key="2026-12-09-pm", target_date="2026-12-09", stories=stories,
        entries_by_id=_ENTRIES, funnel_stats=None, font_css="")


class BriefRenderTests(unittest.TestCase):
    def test_brief_article_class_id_and_kicker(self) -> None:
        html = _evening([_brief()])
        self.assertIn('<article class="story brief-story" id="story-E7">', html)
        self.assertIn('<span class="kicker-brief">简讯</span>', html)
        self.assertIn("简讯正文一句。", html)

    def test_group_head_only_when_topic_has_brief(self) -> None:
        html = _evening([_deep(), _brief(), _deep("E2", "politics", "政治深度", 2)])
        self.assertEqual(html.count('<div class="brief-group-head">本板块简讯 · 未经联网复核</div>'), 1)
        self.assertNotIn('<div class="brief-group-head">', _evening([_deep()]))

    def test_section_count_splits_deep_and_brief(self) -> None:
        html = _evening([_deep(), _brief()])
        self.assertIn("1 深度 · 1 简讯", html)
        self.assertIn("0 深度 · 1 简讯", _evening([_brief()]))

    def test_highlights_only_pick_deep(self) -> None:
        html = _evening([_deep(entry=2), _brief(entry=1), _deep("E5", "politics", "政治深度", 3)])
        lead = html.split('class="brief-lead"', 1)[1].split("</section>", 1)[0]
        self.assertIn("深度标题", lead)
        self.assertNotIn("简讯标题", lead)

    def test_rail_marks_brief(self) -> None:
        html = _evening([_deep(), _brief()])
        self.assertIn('class="rail-link is-brief" href="#story-E7"', html)

    def test_morning_section_count_label(self) -> None:
        html = render_morning_html(
            run_key="2026-12-09-am", target_date="2026-12-09",
            sections=[{"topic": "finance", "overview": "", "items": [
                {"story_code": "M1", "headline": "早报一", "brief": "内容。", "entry_ids": [1]}]}],
            stories=[], entries_by_id=_ENTRIES, funnel_stats=None, font_css="")
        self.assertIn("1 条", html)

    def test_css_uses_real_vars_and_brief_rules(self) -> None:
        for marker in (".brief-group-head{", ".brief-group-head + .brief-story{border-top:0}",
                       ".brief-story{", ".brief-story h3{", ".brief-story .kicker-topic{",
                       ".kicker-brief{", ".rail-link.is-brief{", "var(--ink-3)", "var(--rule-strong)"):
            self.assertIn(marker, EDITORIAL_CSS)
        self.assertNotIn("--muted", EDITORIAL_CSS)
        self.assertNotIn("--line:", EDITORIAL_CSS)


class ConciseChunkTests(unittest.TestCase):
    def test_evening_splits_deep_and_brief(self) -> None:
        chunks = render_concise_telegram_chunks(
            edition="evening", target_date="2026-12-09",
            stories=[_deep(), _brief("E4"), _brief("E5", entry=2)])
        joined = "\n".join(chunks)
        self.assertIn("• <code>[E1]</code>", joined)
        self.assertIn("<i>简讯：</i>", joined)
        self.assertIn("◦ <code>[E4]</code>", joined)
        self.assertIn("◦ <code>[E5]</code>", joined)

    def test_morning_does_not_split(self) -> None:
        chunks = render_concise_telegram_chunks(
            edition="morning", target_date="2026-12-09",
            stories=[{"story_code": "M1", "topic": "headlines", "headline": "早报头条", "tier": "brief"}])
        joined = "\n".join(chunks)
        self.assertIn("• <code>[M1]</code>", joined)
        self.assertNotIn("◦", joined)


class PhotoTargetFilterTests(unittest.TestCase):
    def test_brief_never_selected_for_photos(self) -> None:
        stories = [_brief("E1"), _deep("E2", entry=2)]
        codes = select_photo_target_codes(stories, _ENTRIES, max_photos=6)
        self.assertEqual(codes, ["E2"])


class _FakeBriefLLM:
    def __init__(self, result: Any = None, exc: Exception | None = None) -> None:
        self.result, self.exc, self.calls = result, exc, []

    async def complete_json(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.exc is not None:
            raise self.exc
        return self.result


def _local_entries() -> list[dict[str, Any]]:
    return [
        {"id": 1, "importance_score": 5, "summary_zh": "低分摘要。", "url": "https://example.com/1"},
        {"id": 2, "importance_score": 9, "summary_zh": "高分摘要第一句。高分摘要第二句，继续补充。",
         "url": "https://example.com/2"},
    ]


def _brief_item(**overrides: Any) -> EveningStoryPlanItem:
    base: dict[str, Any] = {"topic": "finance", "tier": "brief", "headline_hint": "据测试报道",
                            "entry_ids": [1, 2], "storyline_key": "test-key"}
    base.update(overrides)
    return EveningStoryPlanItem(**base)


class BriefOneTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_writes_facts_text_and_links(self) -> None:
        llm = _FakeBriefLLM(BriefStorySummary(headline="简讯标题", brief="正文仅五句以内的浓缩内容。"))
        story = await brief_one(llm_client=llm, target_date="2026-12-09", item=_brief_item(),
                                local_entries=_local_entries(), ref_ms=NOW_MS)
        self.assertEqual(llm.calls[0]["stage"], "digest_brief")
        self.assertIs(llm.calls[0]["schema_cls"], BriefStorySummary)
        self.assertEqual(llm.calls[0]["max_tokens"], 2048)
        self.assertEqual(story["tier"], "brief")
        self.assertEqual(story["headline"], "简讯标题")
        self.assertEqual(story["facts_text"], "正文仅五句以内的浓缩内容。")
        self.assertEqual(story["perspectives_text"], "")
        self.assertEqual(story["community_text"], "")
        self.assertTrue(story["links"])
        self.assertEqual(story["enrichment_stats"], {"brief_fallback": False, "rule_only": False})
        self.assertFalse(story["upgraded_from_morning"])
        self.assertFalse(story["is_github_spotlight"])
        self.assertEqual(story["visual_blocks"], {})

    async def test_llm_failure_falls_back_to_top_entry_summary(self) -> None:
        llm = _FakeBriefLLM(exc=TransientLLMError("boom"))
        story = await brief_one(llm_client=llm, target_date="2026-12-09", item=_brief_item(),
                                local_entries=_local_entries(), ref_ms=NOW_MS)
        self.assertTrue(story["facts_text"].startswith("高分摘要第一句。"))
        self.assertEqual(story["enrichment_stats"], {"brief_fallback": True, "rule_only": False})

    async def test_rule_only_makes_zero_llm_calls(self) -> None:
        llm = _FakeBriefLLM(exc=AssertionError("must not be called"))
        item = _brief_item().model_copy(update={"rule_only": True})
        stories = await run_briefs(
            llm_client=llm, target_date="2026-12-09", items=[item],
            entries_by_id={1: _local_entries()[0], 2: _local_entries()[1]}, ref_ms=NOW_MS)
        self.assertEqual(llm.calls, [])
        self.assertEqual(stories[0]["enrichment_stats"], {"brief_fallback": True, "rule_only": True})
        self.assertTrue(stories[0]["facts_text"].startswith("高分摘要第一句。"))

    def test_prompt_contract(self) -> None:
        system, user = build_brief_story_prompts(
            uk_date="2026-12-09", topic="finance", headline_hint="据测试报道",
            entries=_local_entries(), now_ms=NOW_MS)
        self.assertIn("5 sentences", user)
        self.assertIn("summary_zh", user)
        self.assertNotIn("web_evidence", user)
        self.assertIn('"headline": str(<=120)', system)
        self.assertIn('"brief": str(<=600)', system)
        self.assertIn("不写建议", user)


class _DigestLLM:
    async def complete_json(self, **kwargs: Any) -> Any:
        stage = kwargs.get("stage")
        if stage == "digest_select":
            return EveningSelectionPlan(stories=[
                EveningStoryPlanItem(topic=t, headline_hint=f"{t} 标题", entry_ids=[i])
                for t, i in (("headlines", 1), ("politics", 2), ("finance", 3), ("tech_ai", 4))])
        if stage == "digest_dossier":
            return EveningStoryDossier(headline="深度故事", verified_facts="事实层。",
                                       perspectives="立场层。", community_and_experts="社区观点。")
        raise AssertionError(f"unexpected stage {stage}")


class _FakeIntelRepo:
    def __init__(self, by_topic: dict[str, list[dict[str, Any]]]) -> None:
        self._by_topic = by_topic

    async def fetch_unassigned_for_digest(self, **_kwargs: Any) -> dict[str, list[dict[str, Any]]]:
        return self._by_topic


class _FakeDigestRepo:
    async def get_digest(self, _run_key: str) -> None:
        return None

    async def commit_synthesized_digest(self, **_kwargs: Any) -> None:
        return None


class _FakeArchive:
    def __init__(self, root: Path) -> None:
        self.root, self.html = root, {}

    def write_daily(self, run_key: str, content: str) -> Path:
        path = self.root / f"{run_key}.md"
        path.write_text(content, encoding="utf-8")
        return path

    def write_html(self, run_key: str, content: str) -> Path:
        path = self.root / f"{run_key}.html"
        path.write_text(content, encoding="utf-8")
        self.html[run_key] = content
        return path


class _FakeStoryRepo:
    def __init__(self) -> None:
        self.replace_calls: list[dict[str, Any]] = []

    async def list_stories_for_run(self, _run_key: str) -> list[dict[str, Any]]:
        return []

    async def list_recent_stories(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def replace_run_stories(self, run_key: str, target_date: str, edition: str,
                                  stories: list[dict[str, Any]]) -> None:
        self.replace_calls.append({"run_key": run_key, "stories": stories})


class WebSearchNoneTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_daily_digest_with_web_search_none_and_photos_enabled(self) -> None:
        by_topic = {
            topic: [{"id": i, "topic": topic, "importance_score": 8, "title_zh": f"标题{i}",
                     "summary_zh": f"摘要{i}。", "url": f"https://example.com/{i}",
                     "published_at_ms": NOW_MS}]
            for topic, i in (("headlines", 1), ("politics", 2), ("finance", 3), ("tech_ai", 4))
        }
        story_repo = _FakeStoryRepo()
        with tempfile.TemporaryDirectory() as tmp:
            archive = _FakeArchive(Path(tmp))
            result = await run_daily_digest(
                llm_client=_DigestLLM(), intel_repo=_FakeIntelRepo(by_topic),
                digest_repo=_FakeDigestRepo(), markdown_archive=archive, story_repo=story_repo,
                web_search=None, uk_date="2026-12-09", now_ms=NOW_MS, min_per_topic=1,
                html_briefing_enabled=True, html_embed_fonts=False,
                html_evening_images_enabled=True, html_evening_max_photos=6)
        self.assertEqual(result["status"], "synthesized")
        self.assertTrue(story_repo.replace_calls)
        stories = story_repo.replace_calls[-1]["stories"]
        self.assertEqual([s["story_code"] for s in stories], ["E1", "E2", "E3", "E4"])
        self.assertTrue(all(s.get("tier") == "deep" for s in stories))


if __name__ == "__main__":
    unittest.main()
