"""Offline tests for evening_briefs.normalize_plan deep/brief allocation (v0.3.1)."""

from __future__ import annotations

import unittest
from collections import Counter
from typing import Any

from pydantic import ValidationError

from src.common.schemas import EveningStoryPlanItem
from src.common.topics import ACTIVE_TOPICS
from src.config import AppConfig, PipelineConfig
from src.pipeline.evening_briefs import normalize_plan
from src.pipeline.morning_digest import _truncate_sentence  # noqa: F401  (re-export guard)
from src.pipeline.digest_synthesizer import _safe_progress  # noqa: F401
from src.pipeline.story_repetition import filter_repeats, load_reported_memory


def _entry(entry_id: int, topic: str, score: int = 8) -> dict[str, Any]:
    return {
        "id": entry_id, "topic": topic,
        "title_zh": f"{topic} 标题 {entry_id}", "raw_title": f"{topic} title {entry_id}",
        "summary_zh": f"{topic} 条目 {entry_id} 摘要。", "importance_score": score,
        "published_at_ms": 1_700_000_000_000 + entry_id * 60_000,
        "url": f"https://news.example.com/{entry_id}", "storyline_key": "",
    }


class Env:
    """Builds by_topic/entries_by_id/items with sequential ids across topics."""

    def __init__(self) -> None:
        self.next_id = 1
        self.by_topic: dict[str, list[dict[str, Any]]] = {t: [] for t in ACTIVE_TOPICS}
        self.entries: dict[int, dict[str, Any]] = {}
        self.items: list[EveningStoryPlanItem] = []

    def add_entry(self, topic: str, score: int = 8) -> int:
        entry_id = self.next_id
        self.next_id += 1
        row = _entry(entry_id, topic, score=score)
        self.by_topic[topic].append(row)
        self.entries[entry_id] = row
        return entry_id

    def add_item(self, topic: str, *, tier: str | None = "deep", score: int = 8) -> EveningStoryPlanItem:
        entry_id = self.add_entry(topic, score=score)
        kwargs: dict[str, Any] = {}
        if tier is not None:
            kwargs["tier"] = tier
        item = EveningStoryPlanItem(
            topic=topic, headline_hint=f"LLM-{topic}-{entry_id}", entry_ids=[entry_id], **kwargs)
        self.items.append(item)
        return item


def _normalize(env: Env, **overrides: Any) -> list[EveningStoryPlanItem]:
    kwargs: dict[str, Any] = dict(
        entries_by_id=env.entries, min_per_topic=1, deep_max_per_topic=3,
        brief_max_per_topic=3, deep_max_total=10, max_total=20, exclude_ids=set())
    kwargs.update(overrides)
    return normalize_plan(env.items, env.by_topic, **kwargs)


def _counts(out: list[EveningStoryPlanItem], tier: str) -> Counter:
    return Counter(item.topic for item in out if item.tier == tier)


class TestEveningPlan(unittest.TestCase):
    def test_r1_min_two_upgrades_brief_to_deep_per_topic(self) -> None:
        env = Env()
        for topic in ACTIVE_TOPICS:
            env.add_item(topic, tier="deep")
            env.add_item(topic, tier="brief")
        out = _normalize(env, min_per_topic=2)
        self.assertEqual(_counts(out, "deep"), Counter({t: 2 for t in ACTIVE_TOPICS}))
        self.assertEqual(_counts(out, "brief"), Counter())

    def test_upgraded_brief_gets_queries_filled_without_overwriting_existing(self) -> None:
        env = Env()
        env.add_item("headlines", tier="deep")
        brief = env.add_item("headlines", tier="brief")  # all three queries empty, as prompt requires
        self.assertEqual((brief.fact_query, brief.community_query, brief.expert_query), ("", "", ""))
        env.add_item("finance", tier="deep")
        custom_id = env.add_entry("finance")
        env.items.append(EveningStoryPlanItem(
            topic="finance", headline_hint="Finance custom headline", entry_ids=[custom_id],
            tier="brief", fact_query="custom fact query"))
        out = _normalize(env, min_per_topic=2)
        upgraded = [i for i in out if i.tier == "deep" and i.headline_hint == brief.headline_hint]
        self.assertEqual(len(upgraded), 1)
        self.assertEqual(
            (upgraded[0].fact_query, upgraded[0].community_query, upgraded[0].expert_query),
            (brief.headline_hint[:200],) * 3)
        custom = [i for i in out if i.tier == "deep" and i.headline_hint == "Finance custom headline"]
        self.assertEqual(len(custom), 1)
        self.assertEqual(custom[0].fact_query, "custom fact query")  # LLM-given query not overwritten
        self.assertEqual(custom[0].community_query, "Finance custom headline")
        self.assertEqual(custom[0].expert_query, "Finance custom headline")

    def test_r1_min_two_fills_from_by_topic_when_no_brief_item(self) -> None:
        env = Env()
        for topic in ACTIVE_TOPICS:
            env.add_item(topic, tier="deep")
            env.add_entry(topic)  # spare candidate only in by_topic
        out = _normalize(env, min_per_topic=2)
        self.assertEqual(_counts(out, "deep"), Counter({t: 2 for t in ACTIVE_TOPICS}))

    def test_a1_topic_without_llm_items_still_gets_deep(self) -> None:
        env = Env()
        for _ in range(4):
            env.add_item("headlines")
        for _ in range(3):
            env.add_item("politics")
        for _ in range(3):
            env.add_item("finance")
        env.add_entry("tech_ai")
        env.add_entry("tech_ai")
        out = _normalize(env, deep_max_per_topic=4, deep_max_total=10)
        self.assertGreaterEqual(_counts(out, "deep")["tech_ai"], 1)
        self.assertLessEqual(sum(_counts(out, "deep").values()), 10)

    def test_a2_all_items_without_tier_overflow_demoted_to_brief_not_dropped(self) -> None:
        env = Env()
        for topic in ACTIVE_TOPICS:
            for _ in range(4):
                env.add_item(topic, tier=None)  # schema default: deep
        out = _normalize(env, deep_max_per_topic=4)
        deep_n = sum(_counts(out, "deep").values())
        self.assertLessEqual(deep_n, 10)
        self.assertEqual(deep_n, 10)
        self.assertEqual(len(out), 16)  # 10 deep + 6 demoted brief, nothing dropped
        out_ids = [i for item in out for i in item.entry_ids]
        self.assertEqual(len(out_ids), len(set(out_ids)))
        self.assertEqual(set(out_ids), set(env.entries))

    def test_a3_twenty_two_items_truncated_to_max_total(self) -> None:
        env = Env()
        for topic, n in zip(ACTIVE_TOPICS, (6, 6, 5, 5)):
            for _ in range(n):
                env.add_item(topic, tier=None)
        self.assertEqual(len(env.items), 22)
        out = _normalize(env, deep_max_per_topic=6, max_total=20)
        self.assertEqual(len(out), 20)
        self.assertTrue(all(item.headline_hint.startswith("LLM-") for item in out))

    def test_a4_excluded_brief_item_not_upgraded_back_to_deep(self) -> None:
        env = Env()
        deep_item = env.add_item("headlines", tier="deep", score=8)
        brief_item = env.add_item("headlines", tier="brief", score=10)
        spare_id = env.add_entry("headlines", score=9)
        out = _normalize(env, min_per_topic=2, exclude_ids={brief_item.entry_ids[0]})
        by_headline = {item.headline_hint: item for item in out if item.topic == "headlines"}
        self.assertEqual(by_headline[brief_item.headline_hint].tier, "brief")
        headlines_deep = [i for item in out if item.topic == "headlines" and item.tier == "deep"
                          for i in item.entry_ids]
        self.assertIn(deep_item.entry_ids[0], headlines_deep)
        self.assertIn(spare_id, headlines_deep)
        self.assertNotIn(brief_item.entry_ids[0], headlines_deep)

    def test_entry_ids_deduped_within_and_across_tiers(self) -> None:
        env = Env()
        first = env.add_item("headlines", tier="deep")
        env.add_item("headlines", tier="deep")
        dup = EveningStoryPlanItem(
            topic="headlines", headline_hint="dup", tier="brief",
            entry_ids=[first.entry_ids[0], first.entry_ids[0], 999999])
        env.items.append(dup)
        out = _normalize(env, deep_max_per_topic=3)
        all_ids = [i for item in out for i in item.entry_ids]
        self.assertEqual(len(all_ids), len(set(all_ids)))
        self.assertNotIn(999999, all_ids)

    def test_return_order_topics_then_deep_before_brief(self) -> None:
        env = Env()
        for topic in reversed(ACTIVE_TOPICS):
            env.add_item(topic, tier="brief")
            env.add_item(topic, tier="deep")
        out = _normalize(env)
        seen = [(ACTIVE_TOPICS.index(item.topic), item.tier == "brief") for item in out]
        self.assertEqual(seen, sorted(seen))

    def test_case1_deep_counts_multiset(self) -> None:
        env = Env()
        for topic, n in zip(ACTIVE_TOPICS, (3, 3, 4, 4)):
            for _ in range(n):
                env.add_item(topic)
        out = _normalize(env, brief_max_per_topic=0)
        counts = sorted(_counts(out, "deep").get(t, 0) for t in ACTIVE_TOPICS)
        self.assertEqual(counts, [2, 2, 3, 3])

    def test_case2_deep_counts_multiset(self) -> None:
        env = Env()
        for topic, n in zip(ACTIVE_TOPICS, (2, 5, 5, 2)):
            for _ in range(n):
                env.add_item(topic)
        out = _normalize(env, brief_max_per_topic=0)
        counts = sorted(_counts(out, "deep").get(t, 0) for t in ACTIVE_TOPICS)
        self.assertEqual(counts, [2, 2, 3, 3])


class TestEveningConfigGuard(unittest.TestCase):
    def test_r3_min_times_topics_over_deep_cap_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            AppConfig(pipeline=PipelineConfig(evening_stories_per_topic_min=3, evening_deep_max_total=10))
        # boundary: min * 4 == cap is accepted
        AppConfig(pipeline=PipelineConfig(evening_stories_per_topic_min=2, evening_deep_max_total=10))


CUTOFF_MS = 1_765_267_200_000


def _plan_item(entry_id: int, key: str, *, tier: str = "deep") -> EveningStoryPlanItem:
    return EveningStoryPlanItem(
        topic="headlines", headline_hint="重复事件", entry_ids=[entry_id],
        storyline_key=key, tier=tier)  # type: ignore[arg-type]


class TestFilterRepeats(unittest.TestCase):
    def _memory(self) -> list[dict[str, Any]]:
        return [{"ref": "2026-12-08-pm:E1", "headline": "重复事件", "storyline_key": "dup-key",
                 "entities": [], "created_at_ms": CUTOFF_MS}]

    def test_stale_repeat_dropped_and_excluded(self) -> None:
        item = _plan_item(1, "dup-key")
        entries = {1: {"id": 1, "published_at_ms": CUTOFF_MS - 1_000}}
        kept, excluded, dropped = filter_repeats([item], self._memory(), entries, cutoff_ms=CUTOFF_MS)
        self.assertEqual(kept, [])
        self.assertEqual(excluded, {1})
        self.assertEqual(dropped, ["重复事件"])

    def test_newer_published_entry_kept_for_llm(self) -> None:
        item = _plan_item(2, "dup-key")
        entries = {2: {"id": 2, "published_at_ms": CUTOFF_MS + 1_000}}
        kept, excluded, dropped = filter_repeats([item], self._memory(), entries, cutoff_ms=CUTOFF_MS)
        self.assertEqual(kept, [item])
        self.assertEqual(excluded, set())
        self.assertEqual(dropped, [])


class _FakeMemoryRepo:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows, self.calls = rows, []

    async def build_reported_memory(self, run_keys: list[str]) -> list[dict[str, Any]]:
        self.calls.append(list(run_keys))
        return list(self.rows)


class TestPreviousPmMemory(unittest.IsolatedAsyncioTestCase):
    async def test_loads_only_evening_keys(self) -> None:
        repo = _FakeMemoryRepo([{"ref": "2026-12-08-pm:E1", "created_at_ms": CUTOFF_MS}])
        rows = await load_reported_memory(repo, "2026-12-09", {})
        self.assertEqual(repo.calls[0][0], "2026-12-08-pm")
        self.assertTrue(all(key.endswith("-pm") for key in repo.calls[0]))
        self.assertEqual(rows[0]["ref"], "2026-12-08-pm:E1")

    async def test_missing_builder_returns_empty_with_warning(self) -> None:
        with self.assertLogs("src.pipeline.story_repetition", level="WARNING"):
            self.assertEqual(await load_reported_memory(object(), "2026-12-09", {}), [])


if __name__ == "__main__":
    unittest.main()
