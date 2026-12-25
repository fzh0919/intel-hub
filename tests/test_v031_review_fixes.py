"""Review-fix tests for the evening floating-deep + brief column (M6 fallback, caps, coding, config)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from src.common.schemas import EveningSelectionPlan, EveningStoryDossier, EveningStoryPlanItem
from src.pipeline.candidate_pool import _cap_per_source
from src.pipeline.digest_synthesizer import _select_plan, _split_and_code, run_daily_digest
from src.pipeline.llm_client import TransientLLMError
from tests.test_l4_digests_v2 import (
    NOW_MS, FakeArchive, FakeDigestRepo, FakeIntelRepo, FakeStoryRepo, ScriptedLLM, _entry, _fake_enrichment,
)


def _row(i: int, source: str) -> dict[str, Any]:
    return {"id": i, "source_id": source}


class TestCapPerSource(unittest.TestCase):
    def test_cap_orders_capped_first_then_backfills_overflow(self) -> None:
        rows = [_row(i, "A") for i in range(10)] + [_row(100 + i, "B") for i in range(5)]
        out = _cap_per_source(rows, 4, 40)
        self.assertEqual(len(out), 15)
        self.assertEqual([r["id"] for r in out[:4]], [0, 1, 2, 3])  # A capped at 4 in first pass
        self.assertEqual([r["id"] for r in out[4:8]], [100, 101, 102, 103])
        self.assertEqual([r["id"] for r in out[8:]], [4, 5, 6, 7, 8, 9, 104])  # overflow backfilled at the end

    def test_single_source_backfills_up_to_limit(self) -> None:
        out = _cap_per_source([_row(i, "A") for i in range(10)], 4, 8)
        self.assertEqual([r["id"] for r in out], list(range(8)))


class TestSplitAndCode(unittest.TestCase):
    @staticmethod
    def _story(topic: str, tier: str, code: str) -> dict[str, Any]:
        return {"story_code": code, "topic": topic, "tier": tier}

    def test_merge_order_codes_and_enrichment_mapping(self) -> None:
        deep = [self._story("headlines", "deep", "E1"), self._story("politics", "deep", "E2")]
        brief = [self._story("headlines", "brief", "E1")]
        bucket_h, bucket_p = {"facts_web": [{"url": "h"}]}, {"facts_web": [{"url": "p"}]}
        merged, enriched = _split_and_code(deep, brief, {0: bucket_h, 1: bucket_p})
        self.assertEqual([(s["story_code"], s["topic"], s["tier"]) for s in merged],
                         [("E1", "headlines", "deep"), ("E2", "headlines", "brief"), ("E3", "politics", "deep")])
        self.assertIs(enriched["E1"], bucket_h)
        self.assertIs(enriched["E3"], bucket_p)
        self.assertNotIn("E2", enriched)

    def test_empty_deep_enriched_gives_empty_buckets(self) -> None:
        deep = [self._story("headlines", "deep", "E1"), self._story("politics", "deep", "E2")]
        _, enriched = _split_and_code(deep, [], {})
        self.assertEqual(enriched, {"E1": {}, "E2": {}})


def _big_pool() -> dict[str, list[dict[str, Any]]]:
    topics = ("headlines", "politics", "finance", "tech_ai")
    return {t: [_entry(n * 10 + k, t, score=9 - k) for k in range(1, 7)] for n, t in enumerate(topics, start=1)}


class TestSelectionFailureRuleOnlyBriefs(unittest.IsolatedAsyncioTestCase):
    async def test_fallback_emits_briefs_with_zero_brief_llm_calls(self) -> None:
        def boom(_s: str, _u: str) -> Any:
            raise TransientLLMError("select down")

        def dossier(_s: str, _u: str) -> EveningStoryDossier:
            return EveningStoryDossier(headline="深度", verified_facts="事实", perspectives="立场",
                                       community_and_experts="社区")

        llm = ScriptedLLM({"digest_select": boom, "digest_dossier": dossier})
        story_repo = FakeStoryRepo(morning=[])
        with tempfile.TemporaryDirectory() as tmp, patch(
            "src.pipeline.digest_synthesizer.enrich_evening_stories", new=_fake_enrichment
        ):
            await run_daily_digest(
                llm_client=llm, intel_repo=FakeIntelRepo(_big_pool()), digest_repo=FakeDigestRepo(),
                markdown_archive=FakeArchive(Path(tmp)), story_repo=story_repo,
                web_search=object(), uk_date="2026-12-07", now_ms=NOW_MS, tavily_budget=8, concurrency=2,
                max_total_stories=24, deep_max_per_topic=2, deep_max_total=8)
        stages = [c["stage"] for c in llm.calls]
        self.assertNotIn("digest_brief", stages)
        stories = story_repo.replace_calls[-1]["stories"]
        briefs = [s for s in stories if s["tier"] == "brief"]
        self.assertEqual(len(briefs), 4 * 3)
        self.assertTrue(all(s["enrichment_stats"]["rule_only"] for s in briefs))


class TestSelectPlanConfig(unittest.IsolatedAsyncioTestCase):
    async def _run(
        self, cutoff_ms: int | None, **kwargs: Any,
    ) -> tuple[ScriptedLLM, tuple[list[EveningStoryPlanItem], dict[str, Any]]]:
        pool = _big_pool()
        llm = ScriptedLLM({"digest_select": lambda *_: (_ for _ in ()).throw(TransientLLMError("x"))})
        plan = await _select_plan(
            llm, "2026-12-09", pool, [], min_per_topic=1, max_per_topic=3, max_total=20, ref_ms=NOW_MS,
            yesterday_memory=[{"ref": "2026-12-08-pm:E1", "storyline_key": "k",
                               "headline": "k", "entities": [], "created_at_ms": 1}],
            yesterday_cutoff_ms=cutoff_ms, **kwargs)
        return llm, plan

    async def test_brief_max_reaches_selection_prompt(self) -> None:
        llm, _ = await self._run(None, brief_max_per_topic=5)
        self.assertIn("up to 5 BRIEF", llm.calls[0]["user_prompt"])

    async def test_llm_supplied_rule_only_is_ignored(self) -> None:
        pool = _big_pool()
        item = EveningStoryPlanItem.model_validate(
            {"topic": "headlines", "headline_hint": "h", "entry_ids": [11], "tier": "brief", "rule_only": True})
        self.assertTrue(item.rule_only)  # exclude=True does not stop parsing it from LLM JSON
        llm = ScriptedLLM({"digest_select": EveningSelectionPlan(stories=[item])})
        plan, _stats = await _select_plan(
            llm, "2026-12-09", pool, [], min_per_topic=1, max_per_topic=3, max_total=20, ref_ms=NOW_MS)
        self.assertTrue(plan)
        self.assertFalse(any(p.rule_only for p in plan))

    async def test_no_cutoff_keeps_matching_items(self) -> None:
        _llm, (plan, stats) = await self._run(None)
        self.assertTrue(plan)
        self.assertEqual(stats["stale_dropped"], 0)
        with patch(
            "src.pipeline.digest_synthesizer.filter_repeats",
            side_effect=lambda items, *a, **k: (items, set(k.get("exclude_ids") or ()), []),
        ) as filt:
            await self._run(123)
            filt.assert_called_once()
