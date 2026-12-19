"""Offline tests for the v0.5.0 morning planner validation and deterministic fallback."""

from __future__ import annotations

import unittest
from typing import Any

from src.common.schemas import MorningPlan, MorningPlanItem
from src.pipeline.llm_client import TransientLLMError
from src.pipeline.morning_plan import build_morning_plan, validate_plan_stories

NOW_MS = 1_796_567_520_000
CUTOFF_MS = NOW_MS - 3_600_000


def _entry(
    entry_id: int,
    topic: str,
    *,
    headline: str | None = None,
    storyline: str = "",
    published_at_ms: int | None = None,
    score: int = 8,
    entities: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": entry_id,
        "topic": topic,
        "title_zh": headline or f"{topic} synthetic item {entry_id}",
        "summary_zh": f"{topic} synthetic summary {entry_id}",
        "importance_score": score,
        "published_at_ms": NOW_MS if published_at_ms is None else published_at_ms,
        "storyline_key": storyline,
        "entities": [{"display_name": name, "canonical_id": name} for name in (entities or [])],
    }


class FakeLLM:
    def __init__(self, *, result: Any = None, exc: BaseException | None = None) -> None:
        self.result = result
        self.exc = exc
        self.calls: list[dict[str, Any]] = []

    async def complete_json(
        self, *, stage: str, system_prompt: str, user_prompt: str,
        schema_cls: Any, max_tokens: int = 2048, **_kwargs: Any,
    ) -> Any:
        self.calls.append({
            "stage": stage, "system_prompt": system_prompt, "user_prompt": user_prompt,
            "schema_cls": schema_cls, "max_tokens": max_tokens,
        })
        if self.exc is not None:
            raise self.exc
        return self.result


class MorningPlanValidationTests(unittest.TestCase):
    def test_validation_subset_duplicates_topics_caps_and_codes(self) -> None:
        items = [
            {"topic": "headlines", "entry_ids": [1, 999], "headline_hint": "H1", "storyline_key": "s1"},
            {"topic": "finance", "entry_ids": [1, 2], "headline_hint": "F1"},
            {"topic": "bogus", "entry_ids": [3], "headline_hint": "BadTopic"},
            {"topic": "finance", "entry_ids": [1], "headline_hint": "DupOnly"},
            {"topic": "tech_ai", "entry_ids": [5], "headline_hint": "T-follow",
             "follow_up_of": "2026-12-18-pm:E6"},
            {"topic": "tech_ai", "entry_ids": [3], "headline_hint": "T-normal"},
            {"topic": "politics", "entry_ids": [4], "headline_hint": "P1"},
        ]
        with self.assertLogs("src.pipeline.morning_plan", level="INFO") as captured:
            by_topic, skipped = validate_plan_stories(
                items,
                run_key="2026-12-19-am",
                allowed_ids={1, 2, 3, 4, 5, 6, 7},
                memory_refs={"2026-12-18-pm:E6"},
                max_total_stories=16,
            )
        self.assertEqual(skipped, 2)
        flattened = [(story["story_code"], story["topic"], story["headline_hint"],
                      story["entry_ids"]) for topic in ("headlines", "politics", "finance", "tech_ai")
                     for story in by_topic[topic]]
        self.assertEqual(flattened, [
            ("M1", "headlines", "H1", [1]),
            ("M2", "politics", "P1", [4]),
            ("M3", "finance", "F1", [2]),
            ("M4", "tech_ai", "T-normal", [3]),
            ("M5", "tech_ai", "T-follow", [5]),
        ])
        logs = "\n".join(captured.output)
        self.assertIn("repetition drop run_key=2026-12-19-am reason=invalid_topic headline=BadTopic", logs)
        self.assertIn("repetition drop run_key=2026-12-19-am reason=duplicate_entry_ids headline=DupOnly", logs)
        self.assertIn("morning plan duplicate entry_id", logs)

    def test_hallucinated_follow_up_is_cleared_with_warning(self) -> None:
        items = [{
            "topic": "finance", "entry_ids": [1], "headline_hint": "Invented follow-up",
            "follow_up_of": "2026-12-18-pm:E99", "major_turn": True,
        }]
        with self.assertLogs("src.pipeline.morning_plan", level="WARNING") as captured:
            by_topic, skipped = validate_plan_stories(
                items,
                run_key="2026-12-19-am",
                allowed_ids={1},
                memory_refs={"2026-12-18-pm:E6"},
            )
        self.assertEqual(skipped, 0)
        story = by_topic["finance"][0]
        self.assertEqual(story["follow_up_of"], "")
        self.assertFalse(story["major_turn"])
        self.assertIn("invalid follow_up_of", "\n".join(captured.output))

    def test_topic_and_total_caps_truncate_deterministically_with_logs(self) -> None:
        items = [
            {"topic": "headlines", "entry_ids": [idx], "headline_hint": f"Headline {idx}"}
            for idx in range(1, 8)
        ]
        items.extend(
            {"topic": "politics", "entry_ids": [10 + idx], "headline_hint": f"Politics {idx}"}
            for idx in range(1, 4)
        )
        items.extend(
            {"topic": "finance", "entry_ids": [20 + idx], "headline_hint": f"Finance {idx}"}
            for idx in range(1, 3)
        )
        allowed = set(range(1, 8)) | set(range(11, 14)) | set(range(21, 23))
        with self.assertLogs("src.pipeline.morning_plan", level="INFO") as captured:
            by_topic, skipped = validate_plan_stories(
                items,
                run_key="2026-12-19-am",
                allowed_ids=allowed,
                memory_refs=set(),
                max_total_stories=8,
            )
        headlines = [story["headline_hint"] for story in by_topic["headlines"]]
        self.assertEqual(headlines, [f"Headline {idx}" for idx in range(1, 6)])
        self.assertEqual(len(by_topic["politics"]), 3)
        self.assertEqual(len(by_topic["finance"]), 0)
        self.assertEqual(
            [story["story_code"] for topic in ("headlines", "politics", "finance", "tech_ai")
             for story in by_topic[topic]],
            [f"M{idx}" for idx in range(1, 9)],
        )
        self.assertEqual(skipped, 4)
        logs = "\n".join(captured.output)
        self.assertIn("reason=topic_cap headline=Headline 6", logs)
        self.assertIn("reason=topic_cap headline=Headline 7", logs)
        self.assertIn("reason=total_cap headline=Finance 1", logs)
        self.assertIn("reason=total_cap headline=Finance 2", logs)

    def test_regular_follow_up_ordering_keeps_major_turn_in_normal_order(self) -> None:
        items = [
            {"topic": "tech_ai", "entry_ids": [1], "headline_hint": "Ordinary follow",
             "follow_up_of": "2026-12-18-pm:E6"},
            {"topic": "tech_ai", "entry_ids": [2], "headline_hint": "Major turn",
             "follow_up_of": "2026-12-18-pm:E7", "major_turn": True},
            {"topic": "tech_ai", "entry_ids": [3], "headline_hint": "Normal"},
        ]
        by_topic, _ = validate_plan_stories(
            items, run_key="2026-12-19-am", allowed_ids={1, 2, 3},
            memory_refs={"2026-12-18-pm:E6", "2026-12-18-pm:E7"},
        )
        self.assertEqual(
            [story["headline_hint"] for story in by_topic["tech_ai"]],
            ["Major turn", "Normal", "Ordinary follow"],
        )
        self.assertEqual([story["story_code"] for story in by_topic["tech_ai"]], ["M1", "M2", "M3"])


class MorningPlanFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_regular_planner_success_sets_flag_false_and_keeps_memory_ref(self) -> None:
        by_topic = {"finance": [_entry(1, "finance")]}
        memory = [{"ref": "2026-12-18-pm:E6", "headline": "Prior", "storyline_key": "line-1",
                   "entities": [], "run_key": "2026-12-18-pm", "created_at_ms": CUTOFF_MS}]
        result = MorningPlan(stories=[MorningPlanItem(
            topic="finance", entry_ids=[1], headline_hint="Follow",
            follow_up_of="2026-12-18-pm:E6", major_turn=False)])
        llm = FakeLLM(result=result)
        outcome = await build_morning_plan(
            llm_client=llm, run_key="2026-12-19-am", target_date="2026-12-19",
            by_topic=by_topic, memory=memory, max_total_stories=16, now_ms=NOW_MS,
        )
        self.assertFalse(outcome["planner_fallback"])
        self.assertEqual(llm.calls[0]["stage"], "morning_plan")
        self.assertIs(llm.calls[0]["schema_cls"], MorningPlan)
        self.assertEqual(outcome["by_topic"]["finance"][0]["follow_up_of"], "2026-12-18-pm:E6")
        self.assertEqual(outcome["stats"]["follow_up"], 1)
        self.assertEqual(outcome["stats"]["major_turn"], 0)
        self.assertEqual(outcome["stats"]["planned"], 1)

    async def test_planner_failure_fallback_drops_stale_and_merges_by_priority(self) -> None:
        stale = _entry(
            10, "headlines", headline="Example Corp unveils Alpha product",
            storyline="line-alpha", published_at_ms=CUTOFF_MS - 1000,
            entities=["Example Corp"],
        )
        fresh_same = _entry(
            11, "headlines", headline="Example Corp unveils Alpha product",
            storyline="line-alpha", published_at_ms=CUTOFF_MS + 1000,
            entities=["Example Corp"],
        )
        merged_high = _entry(
            20, "finance", headline="Beta merger talks confirmed", storyline="line-beta",
            published_at_ms=CUTOFF_MS + 2000, score=9,
        )
        merged_low = _entry(
            21, "headlines", headline="Beta merger talks confirmed", storyline="line-beta",
            published_at_ms=CUTOFF_MS + 1500, score=7,
        )
        normal = _entry(
            30, "politics", headline="Gamma election bill passes", storyline="line-gamma",
            published_at_ms=CUTOFF_MS + 3000,
        )
        by_topic = {
            "headlines": [stale, fresh_same, merged_low],
            "finance": [merged_high],
            "politics": [normal],
        }
        memory = [{
            "ref": "2026-12-18-pm:E6", "run_key": "2026-12-18-pm", "story_code": "E6",
            "topic": "headlines", "headline": "Example Corp unveils Alpha product",
            "facts_text": "Prior facts", "storyline_key": "line-alpha",
            "entities": ["Example Corp"], "created_at_ms": CUTOFF_MS,
        }]
        llm = FakeLLM(exc=TransientLLMError("planner 503"))
        with self.assertLogs("src.pipeline.morning_plan", level="INFO") as captured:
            outcome = await build_morning_plan(
                llm_client=llm, run_key="2026-12-19-am", target_date="2026-12-19",
                by_topic=by_topic, memory=memory, max_total_stories=16, now_ms=NOW_MS,
            )
        self.assertTrue(outcome["planner_fallback"])
        self.assertEqual(outcome["stats"]["stale_dropped"], 1)
        self.assertEqual(outcome["stats"]["in_run_merged"], 1)
        self.assertEqual(outcome["stats"]["planned"], 3)
        by_story_topic = outcome["by_topic"]
        self.assertEqual([s["entry_ids"] for s in by_story_topic["headlines"]], [[11]])
        self.assertEqual([s["entry_ids"] for s in by_story_topic["politics"]], [[30]])
        self.assertEqual([s["entry_ids"] for s in by_story_topic["finance"]], [[20, 21]])
        self.assertEqual(by_story_topic["headlines"][0]["story_code"], "M1")
        self.assertEqual(by_story_topic["politics"][0]["story_code"], "M2")
        self.assertEqual(by_story_topic["finance"][0]["story_code"], "M3")
        logs = "\n".join(captured.output)
        self.assertIn("reason=stale_memory headline=Example Corp unveils Alpha product", logs)
        self.assertIn("repetition merge run_key=2026-12-19-am reason=cross_topic_merge", logs)
        self.assertIn("morning plan failed", logs)

    async def test_planner_failure_without_previous_pm_cutoff_skips_stale_drop(self) -> None:
        old_entry = _entry(
            1, "headlines", headline="Example Corp unveils Alpha product",
            storyline="line-alpha", published_at_ms=CUTOFF_MS - 1000,
        )
        memory = [{
            "ref": "2026-12-18-am:M1", "run_key": "2026-12-18-am", "story_code": "M1",
            "topic": "headlines", "headline": "Example Corp unveils Alpha product",
            "facts_text": "Prior", "storyline_key": "line-alpha",
            "entities": [], "created_at_ms": CUTOFF_MS,
        }]
        outcome = await build_morning_plan(
            llm_client=FakeLLM(exc=TransientLLMError("down")),
            run_key="2026-12-19-am", target_date="2026-12-19",
            by_topic={"headlines": [old_entry]}, memory=memory,
            max_total_stories=16, now_ms=NOW_MS,
        )
        self.assertTrue(outcome["planner_fallback"])
        self.assertEqual(outcome["stats"]["stale_dropped"], 0)
        self.assertEqual([s["entry_ids"] for s in outcome["by_topic"]["headlines"]], [[1]])


if __name__ == "__main__":
    unittest.main()
