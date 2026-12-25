"""Offline tests for v0.5.0 evening repetition control: filter_repeats, follow-ups, dedupe_in_run."""

from __future__ import annotations

import unittest
from typing import Any

from src.common.schemas import BriefStorySummary, EveningStoryPlanItem
from src.common.topics import ACTIVE_TOPICS
from src.pipeline.briefing_packing import build_brief_story_prompts
from src.pipeline.evening_briefs import (
    _pop_upgradeable, brief_one, normalize_plan,
)
from src.pipeline.llm_client import TransientLLMError
from src.pipeline.story_repetition import (
    dedupe_in_run, filter_repeats, load_reported_memory, previous_pm_cutoff_ms,
    validate_follow_ups,
)

CUTOFF_MS = 1_765_267_200_000


def _entry(entry_id: int, topic: str = "headlines", *, score: int = 8,
           published: int | None = CUTOFF_MS - 1_000, entities: list[Any] | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": entry_id, "topic": topic, "title_zh": f"标题 {entry_id}",
        "summary_zh": f"摘要 {entry_id}。", "importance_score": score, "published_at_ms": published,
        "url": f"https://news.example.com/{entry_id}",
    }
    if entities is not None:
        row["entities"] = entities
    return row


def _memory(ref: str = "2026-12-18-pm:E6", *, headline: str = "昨日旧闻", storyline_key: str = "old-key",
            entities: list[str] | None = None, created: int = CUTOFF_MS, facts: str = "") -> dict[str, Any]:
    return {
        "ref": ref, "headline": headline, "storyline_key": storyline_key,
        "entities": entities or [], "created_at_ms": created, "facts_text": facts,
        "topic": "headlines", "entry_ids": [],
    }


def _item(entry_id: int, *, topic: str = "headlines", tier: str = "deep", headline: str = "事件",
          storyline_key: str = "old-key", score: int = 8, follow_up_of: str = "",
          major_turn: bool = False) -> EveningStoryPlanItem:
    return EveningStoryPlanItem(
        topic=topic, headline_hint=headline, entry_ids=[entry_id], tier=tier,
        storyline_key=storyline_key, follow_up_of=follow_up_of, major_turn=major_turn,
    )


class FilterRepeatsTests(unittest.TestCase):
    def test_strict_match_and_old_entry_is_dropped_and_excluded(self) -> None:
        item = _item(1, storyline_key="old-key", headline="昨日旧闻")
        entries = {1: _entry(1, published=CUTOFF_MS - 5_000)}
        with self.assertLogs("src.pipeline.story_repetition", level="INFO") as logs:
            kept, excluded, dropped = filter_repeats(
                [item], [_memory()], entries, cutoff_ms=CUTOFF_MS, exclude_ids={99}, run_key="2026-12-19-pm")
        self.assertEqual(kept, [])
        self.assertEqual(excluded, {99, 1})
        self.assertEqual(dropped, ["昨日旧闻"])
        self.assertIn("reason=stale", "\n".join(logs.output))
        self.assertIn("run_key=2026-12-19-pm", "\n".join(logs.output))

    def test_strict_match_via_entities_and_headline_without_storyline_key(self) -> None:
        item = _item(2, storyline_key="", headline="Alpha Corp profit jumps")
        entries = {2: _entry(2, entities=[
            {"canonical_id": "alpha-corp", "display_name": "Alpha Corp"}])}
        memory = [_memory(headline="Alpha Corp profit jumps", storyline_key="", entities=["Alpha Corp"])]
        kept, excluded, _dropped = filter_repeats([item], memory, entries, cutoff_ms=CUTOFF_MS)
        self.assertEqual(kept, [])
        self.assertIn(2, excluded)

    def test_match_with_newer_published_entry_is_kept_for_llm(self) -> None:
        item = _item(3, storyline_key="old-key")
        entries = {3: _entry(3, published=CUTOFF_MS + 1)}
        kept, excluded, dropped = filter_repeats([item], [_memory()], entries, cutoff_ms=CUTOFF_MS)
        self.assertEqual(kept, [item])
        self.assertEqual(excluded, set())
        self.assertEqual(dropped, [])

    def test_any_newer_entry_keeps_multi_entry_item(self) -> None:
        item = EveningStoryPlanItem(
            topic="headlines", headline_hint="昨日旧闻", entry_ids=[4, 5], storyline_key="old-key")
        entries = {4: _entry(4, published=CUTOFF_MS - 1), 5: _entry(5, published=CUTOFF_MS + 1)}
        kept, _, dropped = filter_repeats([item], [_memory()], entries, cutoff_ms=CUTOFF_MS)
        self.assertEqual(kept, [item])
        self.assertEqual(dropped, [])

    def test_missing_cutoff_or_published_never_drops(self) -> None:
        item = _item(6, storyline_key="old-key")
        entries = {6: _entry(6, published=None)}
        self.assertEqual(filter_repeats([item], [_memory()], entries, cutoff_ms=None)[0], [item])
        self.assertEqual(filter_repeats([item], [_memory()], entries, cutoff_ms=CUTOFF_MS)[0], [item])

    def test_morning_to_evening_not_misjudged_stale(self) -> None:
        # Same-day -am is never loaded into memory; an old entry matching a morning story survives.
        item = _item(7, storyline_key="morning-only", headline="晨报事件")
        entries = {7: _entry(7, published=CUTOFF_MS - 10)}
        kept, excluded, dropped = filter_repeats([item], [], entries, cutoff_ms=CUTOFF_MS)
        self.assertEqual(kept, [item])
        self.assertEqual(excluded, set())
        self.assertEqual(dropped, [])


class LoadPreviousPmMemoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_weeks_of_evening_issues_are_requested(self) -> None:
        class Repo:
            def __init__(self) -> None:
                self.calls: list[list[str]] = []

            async def build_reported_memory(self, run_keys: list[str]) -> list[dict[str, Any]]:
                self.calls.append(list(run_keys))
                return [_memory()]

        repo = Repo()
        rows = await load_reported_memory(repo, "2026-12-19", {})
        self.assertEqual((repo.calls[0][0], repo.calls[0][-1], len(repo.calls[0])), ("2026-12-18-pm", "2026-12-05-pm", 14))
        self.assertEqual(rows[0]["ref"], "2026-12-18-pm:E6")

    async def test_missing_builder_returns_empty_with_warning(self) -> None:
        with self.assertLogs("src.pipeline.story_repetition", level="WARNING"):
            self.assertEqual(await load_reported_memory(object(), "2026-12-19", {}), [])

    async def test_cutoff_prefers_memory_then_digest_row(self) -> None:
        class DigestRepo:
            def __init__(self) -> None:
                self.keys: list[str] = []

            async def get_digest(self, key: str) -> dict[str, Any] | None:
                self.keys.append(key)
                return {"created_at_ms": 777}

        digest = DigestRepo()
        memory = [_memory(created=CUTOFF_MS)]
        self.assertEqual(await previous_pm_cutoff_ms(memory, digest, "2026-12-19"), CUTOFF_MS)
        self.assertEqual(digest.keys, [])
        self.assertEqual(await previous_pm_cutoff_ms([_memory(created=0)], digest, "2026-12-19"), 777)
        self.assertEqual(digest.keys, ["2026-12-18-pm"])


class ValidateFollowUpsTests(unittest.TestCase):
    def test_hallucinated_ref_cleared_and_warns(self) -> None:
        item = _item(1, follow_up_of="2026-12-18-pm:E99", major_turn=True, tier="deep")
        with self.assertLogs("src.pipeline.story_repetition", level="WARNING") as logs:
            out = validate_follow_ups([item], [_memory()], run_key="2026-12-19-pm")
        self.assertEqual(out[0].follow_up_of, "")
        self.assertFalse(out[0].major_turn)
        self.assertEqual(out[0].tier, "deep")
        self.assertIn("repetition invalid follow_up_of", "\n".join(logs.output))

    def test_ordinary_follow_up_forced_brief_but_major_turn_may_stay_deep(self) -> None:
        ordinary = _item(1, follow_up_of="2026-12-18-pm:E6", tier="deep")
        major = _item(2, follow_up_of="2026-12-18-pm:E6", tier="deep", major_turn=True)
        out = validate_follow_ups([ordinary, major], [_memory()])
        self.assertEqual(out[0].tier, "brief")
        self.assertEqual(out[0].follow_up_of, "2026-12-18-pm:E6")
        self.assertEqual(out[1].tier, "deep")
        self.assertTrue(out[1].major_turn)

    def test_major_turn_without_ref_is_cleared(self) -> None:
        item = _item(3, major_turn=True, tier="deep")
        with self.assertLogs("src.pipeline.story_repetition", level="WARNING"):
            out = validate_follow_ups([item], [_memory()])
        self.assertFalse(out[0].major_turn)
        self.assertEqual(out[0].tier, "deep")


def _dedupe_item(entry_id: int, *, topic: str = "headlines", tier: str = "deep",
                 storyline_key: str = "shared", headline: str = "同一事件") -> EveningStoryPlanItem:
    return EveningStoryPlanItem(
        topic=topic, headline_hint=headline, entry_ids=[entry_id], tier=tier,
        storyline_key=storyline_key)


class DedupeInRunTests(unittest.TestCase):
    def test_same_topic_deep_beats_brief_and_merges_entry_ids(self) -> None:
        brief = _dedupe_item(1, tier="brief", storyline_key="dup")
        deep = _dedupe_item(2, tier="deep", storyline_key="dup")
        entries = {1: _entry(1, score=10), 2: _entry(2, score=5)}
        with self.assertLogs("src.pipeline.story_repetition", level="INFO") as logs:
            kept, merged = dedupe_in_run([brief, deep], entries, run_key="2026-12-19-pm")
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].tier, "deep")
        self.assertEqual(kept[0].entry_ids, [2, 1])
        self.assertEqual(merged, ["同一事件"])
        self.assertIn("reason=in_run_merged", "\n".join(logs.output))

    def test_cross_topic_topic_priority_breaks_score_ties(self) -> None:
        ranked = ["politics", "finance", "tech_ai", "headlines"]
        for left, right in zip(ranked, ranked[1:]):
            a = _dedupe_item(1, topic=left, storyline_key="cross")
            b = _dedupe_item(2, topic=right, storyline_key="cross")
            entries = {1: _entry(1, topic=left, score=7), 2: _entry(2, topic=right, score=7)}
            kept, merged = dedupe_in_run([b, a], entries)
            self.assertEqual(kept[0].topic, left)
            self.assertEqual(merged, ["同一事件"])

    def test_higher_score_wins_before_topic_priority_for_same_tier(self) -> None:
        lower = _dedupe_item(1, topic="politics", storyline_key="cross")
        higher = _dedupe_item(2, topic="headlines", storyline_key="cross")
        entries = {1: _entry(1, topic="politics", score=6),
                   2: _entry(2, topic="headlines", score=9)}
        kept, _ = dedupe_in_run([lower, higher], entries)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].topic, "headlines")

    def test_merged_entry_ids_deduped_and_capped_at_ten(self) -> None:
        deep = EveningStoryPlanItem(
            topic="tech_ai", headline_hint="合并", entry_ids=list(range(1, 9)),
            tier="deep", storyline_key="same")
        brief = EveningStoryPlanItem(
            topic="tech_ai", headline_hint="合并", entry_ids=[8, 9, 10, 11, 12, 13],
            tier="brief", storyline_key="same")
        entries = {i: _entry(i) for i in range(1, 14)}
        kept, merged = dedupe_in_run([brief, deep], entries)
        self.assertEqual(len(merged), 1)
        self.assertEqual(kept[0].entry_ids, list(range(1, 11)))
        self.assertEqual(len(kept[0].entry_ids), len(set(kept[0].entry_ids)))

    def test_unrelated_stories_are_not_merged(self) -> None:
        a = _dedupe_item(1, storyline_key="", headline="Alpha Corp profit jumps")
        b = _dedupe_item(2, storyline_key="", headline="Beta Bank cuts guidance")
        entries = {
            1: _entry(1, entities=[{"canonical_id": "alpha-corp", "display_name": "Alpha Corp"}]),
            2: _entry(2, entities=[{"canonical_id": "beta-bank", "display_name": "Beta Bank"}]),
        }
        kept, merged = dedupe_in_run([a, b], entries)
        self.assertEqual(len(kept), 2)
        self.assertEqual(merged, [])


class MinZeroAndUpgradeTests(unittest.TestCase):
    def _env(self) -> tuple[list[EveningStoryPlanItem], dict[str, list[dict[str, Any]]],
                            dict[int, dict[str, Any]]]:
        next_id = 1
        by_topic: dict[str, list[dict[str, Any]]] = {t: [] for t in ACTIVE_TOPICS}
        entries: dict[int, dict[str, Any]] = {}
        for topic in ACTIVE_TOPICS:
            for _ in range(3):
                row = _entry(next_id, topic)
                by_topic[topic].append(row)
                entries[next_id] = row
                next_id += 1
        return [], by_topic, entries

    def test_min_zero_skips_top_up_padding(self) -> None:
        items, by_topic, entries = self._env()
        only = _dedupe_item(1, topic="headlines", storyline_key="one")
        items.append(only)
        out = normalize_plan(
            items, by_topic, entries_by_id=entries, min_per_topic=0,
            deep_max_per_topic=3, brief_max_per_topic=3, deep_max_total=10, max_total=20)
        self.assertEqual([i.entry_ids for i in out], [[1]])
        self.assertEqual(out[0].tier, "deep")

    def test_ordinary_follow_up_never_upgraded_by_top_up(self) -> None:
        items, by_topic, entries = self._env()
        follow = _dedupe_item(1, topic="headlines", tier="brief", storyline_key="follow")
        follow = follow.model_copy(update={"follow_up_of": "2026-12-18-pm:E6"})
        normal = _dedupe_item(2, topic="headlines", tier="brief", storyline_key="normal")
        out = normalize_plan(
            [follow, normal], by_topic, entries_by_id=entries, min_per_topic=2,
            deep_max_per_topic=3, brief_max_per_topic=3, deep_max_total=10, max_total=20)
        by_id = {item.entry_ids[0]: item for item in out}
        self.assertEqual(by_id[1].tier, "brief")
        self.assertEqual(by_id[2].tier, "deep")

    def test_pop_upgradeable_skips_ordinary_follow_up(self) -> None:
        entries, used = {}, set()
        follow = _dedupe_item(1, topic="headlines", tier="brief", storyline_key="f").model_copy(
            update={"follow_up_of": "2026-12-18-pm:E6"})
        normal = _dedupe_item(2, topic="headlines", tier="brief", storyline_key="n")
        queue = [follow, normal]
        upgraded = _pop_upgradeable(queue, used, set(), entries)
        self.assertIsNotNone(upgraded)
        assert upgraded is not None
        self.assertEqual(upgraded.entry_ids, [2])
        self.assertEqual(upgraded.tier, "deep")
        self.assertEqual([item.entry_ids for item in queue], [[1]])
        self.assertIsNone(_pop_upgradeable(queue, used, set(), entries))

    def test_fallback_plan_keeps_at_least_one_deep(self) -> None:
        from src.pipeline.digest_synthesizer import _fallback_plan
        rows = [_entry(i, "headlines") for i in range(1, 6)]
        plan = _fallback_plan({"headlines": rows}, 0)
        self.assertEqual(sum(1 for item in plan if item.tier == "deep"), 1)
        self.assertEqual(sum(1 for item in plan if item.tier == "brief"), 3)


class _FakeBriefLLM:
    def __init__(self, result: Any = None, exc: Exception | None = None) -> None:
        self.result, self.exc, self.calls = result, exc, []

    async def complete_json(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.exc is not None:
            raise self.exc
        return self.result


class OrdinaryFollowUpBriefTests(unittest.IsolatedAsyncioTestCase):
    def test_prompt_instructs_increment_only_and_keeps_attribution(self) -> None:
        system, user = build_brief_story_prompts(
            uk_date="2026-12-19", topic="finance", headline_hint="据测试报道", entries=[_entry(1)],
            follow_up=True)
        self.assertIn("ONLY the increment", user)
        self.assertIn("<=120 characters", user)
        self.assertIn("据 X 报道", user)
        self.assertIn('"brief": str(<=600)', system)
        _sys, normal = build_brief_story_prompts(
            uk_date="2026-12-19", topic="finance", headline_hint="据测试报道", entries=[_entry(1)])
        self.assertNotIn("ONLY the increment", normal)

    async def test_follow_up_brief_truncated_to_120_chars_with_warning(self) -> None:
        llm = _FakeBriefLLM(BriefStorySummary(headline="据测试报道", brief="增量" * 100))
        item = _item(1, topic="finance", tier="brief", headline="据测试报道",
                     follow_up_of="2026-12-18-pm:E6")
        with self.assertLogs("src.pipeline.evening_briefs", level="WARNING") as logs:
            story = await brief_one(
                llm_client=llm, target_date="2026-12-19", item=item,
                local_entries=[_entry(1, "finance")], ref_ms=CUTOFF_MS)
        self.assertLessEqual(len(story["facts_text"]), 120)
        self.assertEqual(story["follow_up_of"], "2026-12-18-pm:E6")
        self.assertFalse(story["major_turn"])
        self.assertIn("truncated to 120 chars", "\n".join(logs.output))
        self.assertIn("ONLY the increment", llm.calls[0]["user_prompt"])

    async def test_normal_brief_not_truncated_to_120(self) -> None:
        long_brief = "常规简讯" * 50
        llm = _FakeBriefLLM(BriefStorySummary(headline="据测试报道", brief=long_brief))
        item = _item(2, topic="finance", tier="brief", headline="据测试报道")
        story = await brief_one(
            llm_client=llm, target_date="2026-12-19", item=item,
            local_entries=[_entry(2, "finance")], ref_ms=CUTOFF_MS)
        self.assertEqual(story["facts_text"], long_brief)
        self.assertEqual(story["follow_up_of"], "")

    async def test_follow_up_llm_failure_fallback_also_truncated(self) -> None:
        llm = _FakeBriefLLM(exc=TransientLLMError("boom"))
        long_summary = "增量事实" * 100
        item = _item(3, topic="finance", tier="brief", headline="据测试报道",
                     follow_up_of="2026-12-18-pm:E6")
        with self.assertLogs("src.pipeline.evening_briefs", level="WARNING"):
            story = await brief_one(
                llm_client=llm, target_date="2026-12-19", item=item,
                local_entries=[_entry(3, "finance", entities=[]) | {"summary_zh": long_summary}],
                ref_ms=CUTOFF_MS)
        self.assertLessEqual(len(story["facts_text"]), 120)


if __name__ == "__main__":
    unittest.main()
