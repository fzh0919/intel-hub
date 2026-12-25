"""Outlet labels inform the reader but never select stories; no single source fills the morning brief."""

from __future__ import annotations

import unittest
from typing import Any

from pydantic import ValidationError

from src.common.leans import lean_of, note_of
from src.common.schemas import EveningStoryPlanItem
from src.config import AppConfig, SourceConfig
from src.pipeline.briefing_prompts import (
    MORNING_POOL_PER_TOPIC, build_evening_selection_prompts, build_morning_plan_prompts, build_morning_topic_prompts,
    build_story_dossier_prompts,
)
from src.pipeline.candidate_pool import FETCH_FACTOR, _cap_per_source
from src.pipeline.evening_render import _render_story_block
from src.pipeline.evidence import evidence_labels, review_story
from src.pipeline.morning_digest import _fetch_morning_candidates
from tests.test_l4_digests_v2 import FakeIntelRepo, _entry

RULE = "source_lean is a rough label"


def _source(source_id: str, lean: str | None = None) -> dict[str, Any]:
    return {"source_id": source_id, "source_type": "rss", "url": f"https://{source_id}.example/feed", "lean": lean}


def _row(entry_id: int, source_id: str, url: str | None = None) -> dict[str, Any]:
    return {**_entry(entry_id, "politics", url=url or f"https://{source_id}.example/{entry_id}"), "source_id": source_id,
            "raw_text": f"Report number {entry_id} written by {source_id} alone."}


class LeanCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.addCleanup(AppConfig().activate)
        AppConfig.model_validate({"sources": [
            _source("lefty", "left"), _source("lefty2", "left"), _source("middle", "center"),
            _source("righty", "right"), _source("plain")]}).activate()


class LabelTests(LeanCase):
    def test_configuration(self) -> None:
        self.assertEqual([lean_of(name) for name in ("lefty", "righty", "plain", "unknown", None)],
                         ["left", "right", None, None, None])
        AppConfig().activate()
        self.assertIsNone(lean_of("lefty"))
        with self.assertRaises(ValidationError):
            SourceConfig.model_validate(_source("x", "far-left"))

    async def _labels(self, rows: list[dict[str, Any]]) -> tuple[str, str]:
        story = {"headline": "标题", "facts_text": "双方签约。", "entry_ids": [row["id"] for row in rows]}
        await review_story(story, keys=("facts_text",), entries_by_id={row["id"]: row for row in rows})
        return evidence_labels(story)

    async def test_story_shows_how_its_outlets_lean(self) -> None:
        rows = [_row(1, "righty"), _row(2, "lefty"), _row(3, "lefty2"), _row(4, "middle"), _row(5, "plain")]
        self.assertEqual(await self._labels(rows), (
            "多源印证（5 家） · 左 2 · 中 1 · 右 1", "5 independent sources · Left 2 · Center 1 · Right 1"))

    async def test_one_labelled_outlet_shows_nothing(self) -> None:
        self.assertEqual((await self._labels([_row(1, "lefty"), _row(2, "plain")]))[0], "多源印证（2 家）")
        self.assertEqual((await self._labels([_row(1, "lefty")]))[0], "单一来源")

    async def test_two_feeds_of_one_publisher_count_once(self) -> None:
        rows = [_row(1, "lefty", "https://same.example/a"), _row(2, "lefty2", "https://same.example/b")]
        self.assertEqual((await self._labels(rows))[0], "单一来源")


class OutletNoteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.addCleanup(AppConfig().activate)
        notes = {"state": " 官方媒体 ", "state2": "官方媒体", "party": "党报", "braces": "{x} <b>", "plain": "  "}
        AppConfig.model_validate({"sources": [
            {**_source(name), "outlet_note": note} for name, note in notes.items()]}).activate()

    async def _story(self, *sources: str) -> dict[str, Any]:
        rows = [_row(i, name) for i, name in enumerate(sources, start=1)]
        story = {"headline": "标题", "facts_text": "双方签约。", "story_code": "E1", "entry_ids": [r["id"] for r in rows]}
        await review_story(story, keys=("facts_text",), entries_by_id={row["id"]: row for row in rows})
        return story

    def test_configuration(self) -> None:
        self.assertEqual([note_of(name) for name in ("state", "plain", None)], ["官方媒体", None, None])
        with self.assertRaises(ValidationError):
            SourceConfig.model_validate({**_source("x"), "outlet_note": "长" * 21})

    async def test_labels(self) -> None:
        self.assertEqual(evidence_labels(await self._story("state")), ("单一来源 · 官方媒体", "Single source · 官方媒体"))
        self.assertEqual(evidence_labels(await self._story("state", "plain", "state2")),
                         ("多源印证（3 家） · 含官方媒体", "3 independent sources · incl. 官方媒体"))
        self.assertEqual(evidence_labels(await self._story("party", "state"))[0], "多源印证（2 家） · 含党报、官方媒体")
        self.assertEqual(evidence_labels(await self._story("plain"))[0], "单一来源")
        old = {"enrichment_stats": {"evidence": {"level": "single", "publishers": ["a.example"]}}}
        self.assertEqual(evidence_labels(old)[0], "单一来源")

    async def test_braces_and_markup_are_shown_as_text(self) -> None:
        story = await self._story("braces")
        self.assertEqual(evidence_labels(story)[0], "单一来源 · {x} <b>")
        self.assertIn("{x} &lt;b&gt;", _render_story_block(story)[1])

    def test_selection_never_sees_the_note(self) -> None:
        by_topic = {"politics": [_row(1, "state"), _row(2, "party")]}
        for prompt in (
            build_morning_plan_prompts(uk_date="2026-12-25", by_topic=by_topic)[1],
            build_evening_selection_prompts(uk_date="2026-12-25", by_topic=by_topic, morning_stories=[])[1]):
            self.assertNotIn("官方媒体", prompt)
            self.assertNotIn("党报", prompt)


class PromptTests(LeanCase):
    def _writers(self, rows: list[dict[str, Any]]) -> list[str]:
        plan = EveningStoryPlanItem(topic="politics", headline_hint="h", entry_ids=[row["id"] for row in rows])
        return [
            build_story_dossier_prompts(uk_date="2026-12-25", plan_item=plan, local_entries=rows, enriched={})[1],
            build_morning_topic_prompts(uk_date="2026-12-25", topic="politics", stories=[], entries=rows)[1]]

    def test_writers_compare_sides_only_when_both_are_there(self) -> None:
        for prompt in self._writers([_row(1, "lefty"), _row(2, "righty")]):
            self.assertIn(RULE, prompt)
            self.assertIn('"source_lean": "right"', prompt)
        for prompt in self._writers([_row(1, "lefty"), _row(2, "middle")]):
            self.assertNotIn(RULE, prompt)

    def test_selection_never_sees_the_label(self) -> None:
        by_topic = {"politics": [_row(1, "lefty"), _row(2, "righty")]}
        for prompt in (
            build_morning_plan_prompts(uk_date="2026-12-25", by_topic=by_topic)[1],
            build_evening_selection_prompts(uk_date="2026-12-25", by_topic=by_topic, morning_stories=[])[1]):
            self.assertIn("lefty", prompt)
            self.assertNotIn("source_lean", prompt)


class MorningCapTests(unittest.IsolatedAsyncioTestCase):
    async def _pool(self, rows: list[dict[str, Any]], cap: int | None) -> list[str]:
        repo = FakeIntelRepo({"politics": rows})
        by_topic = await _fetch_morning_candidates(
            repo, window_start_ms=0, digest_min_score=6, exclude_source_ids=(), source_soft_cap=cap)
        self.assertEqual(repo.recent_calls[0]["limit"], MORNING_POOL_PER_TOPIC * FETCH_FACTOR)
        return [row["source_id"] for row in by_topic["politics"]]

    async def test_busy_source_makes_room_for_others(self) -> None:
        rows = [_row(i, "busy") for i in range(1, 31)] + [_row(100 + i, f"s{i % 5}") for i in range(10)]
        self.assertEqual((await self._pool(rows, None)).count("busy"), MORNING_POOL_PER_TOPIC)
        capped = await self._pool(rows, 4)
        self.assertEqual((len(capped), capped[:14].count("busy"), capped.count("busy")), (18, 4, 8))
        self.assertEqual(len({*capped}), 6)

    async def test_the_only_source_gets_twice_the_cap(self) -> None:
        self.assertEqual(len(await self._pool([_row(i, "busy") for i in range(1, 31)], 4)), 8)

    def test_highest_ranked_rows_come_first(self) -> None:
        rows = [_row(i, "busy") for i in range(1, 13)] + [_row(100, "other")]
        self.assertEqual([row["id"] for row in _cap_per_source(rows, 4, 40)], [1, 2, 3, 4, 100, 5, 6, 7, 8])
        self.assertEqual(len(_cap_per_source(rows, 0, 40)), 13)

    def test_planner_reads_the_whole_pool(self) -> None:
        rows = [{**_row(i, "busy"), "summary_zh": "长" * 600} for i in range(1, MORNING_POOL_PER_TOPIC + 1)]
        prompt = build_morning_plan_prompts(uk_date="2026-12-25", by_topic={"politics": rows})[1]
        self.assertEqual(prompt.count('"intel_id"'), MORNING_POOL_PER_TOPIC)


if __name__ == "__main__":
    unittest.main()
