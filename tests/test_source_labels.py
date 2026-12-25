"""Outlet labels inform the reader but never select stories; no single source fills the morning brief."""

from __future__ import annotations

import unittest
from typing import Any

from pydantic import ValidationError

from src.common.leans import lean_of
from src.common.schemas import EveningStoryPlanItem
from src.config import AppConfig, SourceConfig
from src.pipeline.briefing_prompts import (
    MORNING_POOL_PER_TOPIC, build_evening_selection_prompts, build_morning_plan_prompts, build_morning_topic_prompts,
    build_story_dossier_prompts,
)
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
        self.assertEqual(repo.recent_calls[0]["limit"], MORNING_POOL_PER_TOPIC * 2)
        return [row["source_id"] for row in by_topic["politics"]]

    async def test_busy_source_makes_room_for_others(self) -> None:
        rows = [_row(i, "busy") for i in range(1, 31)] + [_row(100 + i, f"s{i % 5}") for i in range(10)]
        self.assertEqual((await self._pool(rows, None)).count("busy"), MORNING_POOL_PER_TOPIC)
        capped = await self._pool(rows, 4)
        self.assertEqual((len(capped), capped[:14].count("busy")), (MORNING_POOL_PER_TOPIC, 4))
        self.assertEqual(len({*capped}), 6)

    async def test_the_only_source_still_fills_the_pool(self) -> None:
        self.assertEqual(len(await self._pool([_row(i, "busy") for i in range(1, 31)], 4)), MORNING_POOL_PER_TOPIC)

    def test_planner_reads_the_whole_pool(self) -> None:
        rows = [{**_row(i, "busy"), "summary_zh": "长" * 600} for i in range(1, MORNING_POOL_PER_TOPIC + 1)]
        prompt = build_morning_plan_prompts(uk_date="2026-12-25", by_topic={"politics": rows})[1]
        self.assertEqual(prompt.count('"intel_id"'), MORNING_POOL_PER_TOPIC)


if __name__ == "__main__":
    unittest.main()
