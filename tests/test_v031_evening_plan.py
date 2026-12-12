"""Offline tests for evening_briefs.normalize_plan deep/brief allocation (v0.3.1)."""

from __future__ import annotations

import unittest
from collections import Counter
from typing import Any

from pydantic import ValidationError

from src.common.schemas import ACTIVE_TOPICS, EveningStoryPlanItem
from src.config import PipelineConfig
from src.pipeline.evening_briefs import demote_stale, normalize_plan
from src.pipeline.morning_digest import _truncate_sentence  # noqa: F401  (re-export guard)
from src.pipeline.digest_synthesizer import _safe_progress, _yesterday_evening_context  # noqa: F401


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
            PipelineConfig(evening_stories_per_topic_min=3, evening_deep_max_total=10)
        # boundary: min * 4 == cap is accepted
        PipelineConfig(evening_stories_per_topic_min=2, evening_deep_max_total=10)


CUTOFF_MS = 1_765_267_200_000


def _plan_item(entry_id: int, key: str, *, tier: str = "deep") -> EveningStoryPlanItem:
    return EveningStoryPlanItem(
        topic="headlines", headline_hint="重复事件", entry_ids=[entry_id],
        storyline_key=key, tier=tier)  # type: ignore[arg-type]


class TestDemoteStale(unittest.TestCase):
    def test_stale_repeat_demoted_with_normalized_key_and_per_key_cutoff(self) -> None:
        item = _plan_item(1, "  Fed-Rate ")
        entries = {1: {"id": 1, "extracted_at_ms": CUTOFF_MS - 1_000}}
        yesterday = [{"storyline_key": "fed-rate", "created_at_ms": CUTOFF_MS}]
        out, demoted = demote_stale([item], yesterday, entries)
        self.assertEqual(out[0].tier, "brief")
        self.assertEqual(demoted, {1})

    def test_late_extraction_not_demoted_despite_old_ingest(self) -> None:
        # Ingested/published yesterday, but extracted only today -> genuinely new coverage.
        item = _plan_item(1, "fed-rate")
        entries = {1: {"id": 1, "extracted_at_ms": CUTOFF_MS + 3_600_000,
                       "ingested_at_ms": CUTOFF_MS - 86_400_000,
                       "published_at_ms": CUTOFF_MS - 86_400_000}}
        yesterday = [{"storyline_key": "fed-rate", "created_at_ms": CUTOFF_MS}]
        out, demoted = demote_stale([item], yesterday, entries, cutoff_ms=CUTOFF_MS)
        self.assertEqual(out[0].tier, "deep")
        self.assertEqual(demoted, set())

    def test_explicit_cutoff_overrides_per_key_created_at(self) -> None:
        item = _plan_item(2, "oil")
        entries = {2: {"id": 2, "extracted_at_ms": CUTOFF_MS - 500}}
        yesterday = [{"storyline_key": "oil", "created_at_ms": CUTOFF_MS - 10_000}]
        # Per-key cutoff (older) would not demote; explicit later cutoff does.
        out, demoted = demote_stale([item], yesterday, entries, cutoff_ms=CUTOFF_MS)
        self.assertEqual(out[0].tier, "brief")
        self.assertEqual(demoted, {2})

    def test_brief_items_and_unmatched_keys_untouched(self) -> None:
        brief = _plan_item(3, "oil", tier="brief")
        other = _plan_item(4, "other")
        entries = {3: {"extracted_at_ms": 0}, 4: {"extracted_at_ms": 0}}
        yesterday = [{"storyline_key": "oil", "created_at_ms": CUTOFF_MS}]
        out, demoted = demote_stale([brief, other], yesterday, entries, cutoff_ms=CUTOFF_MS)
        self.assertEqual([i.tier for i in out], ["brief", "deep"])
        self.assertEqual(demoted, set())

    def test_demoted_item_not_upgraded_back_by_top_up(self) -> None:
        env = Env()
        stale_id = env.add_entry("headlines", score=9)
        env.entries[stale_id]["extracted_at_ms"] = CUTOFF_MS - 1_000
        spare_id = env.add_entry("headlines", score=8)
        env.entries[spare_id]["extracted_at_ms"] = CUTOFF_MS + 1_000
        stale = EveningStoryPlanItem(
            topic="headlines", headline_hint="昨日旧闻", entry_ids=[stale_id],
            storyline_key="stale-key", tier="deep")
        demoted_items, demoted_ids = demote_stale(
            [stale], [{"storyline_key": "STALE-KEY", "created_at_ms": CUTOFF_MS}],
            env.entries, cutoff_ms=CUTOFF_MS)
        self.assertEqual(demoted_items[0].tier, "brief")
        out = normalize_plan(
            demoted_items, env.by_topic, entries_by_id=env.entries, min_per_topic=1,
            deep_max_per_topic=3, brief_max_per_topic=3, deep_max_total=10,
            max_total=20, exclude_ids=demoted_ids)
        deep_ids = {i for item in out if item.tier == "deep" for i in item.entry_ids}
        self.assertNotIn(stale_id, deep_ids)  # exclude_ids stops top-up resurrecting it
        self.assertIn(spare_id, deep_ids)     # top-up uses the fresh spare entry instead
        brief_ids = {i for item in out if item.tier == "brief" for i in item.entry_ids}
        self.assertIn(stale_id, brief_ids)


class _FakeRecentStoryRepo:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows, self.calls = rows, []

    async def list_recent_stories(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(kwargs)
        return list(self.rows)


class _FakeYesterdayDigestRepo:
    def __init__(self, created_at_ms: int) -> None:
        self.created_at_ms, self.keys = created_at_ms, []

    async def get_digest(self, uk_date: str) -> dict[str, Any]:
        self.keys.append(uk_date)
        return {"uk_date": uk_date, "created_at_ms": self.created_at_ms}


class TestYesterdayContextSameDayRerun(unittest.IsolatedAsyncioTestCase):
    async def test_current_run_and_today_rows_filtered_not_self_demoted(self) -> None:
        ref_ms = CUTOFF_MS + 86_400_000
        rows = [
            {"run_key": "2026-12-09-pm", "uk_date": "2026-12-09",
             "storyline_key": "self-story", "created_at_ms": CUTOFF_MS},
            {"run_key": "2026-12-09-am", "uk_date": "2026-12-09",
             "storyline_key": "today-story", "created_at_ms": CUTOFF_MS},
            {"run_key": "2026-12-08-pm", "uk_date": "2026-12-08",
             "storyline_key": "old-story", "created_at_ms": CUTOFF_MS},
        ]
        repo = _FakeRecentStoryRepo(rows)
        digest_repo = _FakeYesterdayDigestRepo(CUTOFF_MS)
        filtered, cutoff = await _yesterday_evening_context(
            story_repo=repo, digest_repo=digest_repo, ref_ms=ref_ms,
            run_key="2026-12-09-pm", target_date="2026-12-09")
        self.assertEqual(repo.calls, [{
            "since_ms": ref_ms - 36 * 3_600_000, "edition": "evening", "limit": 30}])
        self.assertEqual([r["storyline_key"] for r in filtered], ["old-story"])
        self.assertEqual(cutoff, CUTOFF_MS)
        self.assertTrue(digest_repo.keys[0].endswith("-pm"))
        entries = {1: {"extracted_at_ms": CUTOFF_MS - 1}, 2: {"extracted_at_ms": CUTOFF_MS - 1}}
        out, demoted = demote_stale(
            [_plan_item(1, "self-story"), _plan_item(2, "old-story")],
            filtered, entries, cutoff_ms=cutoff)
        self.assertEqual([i.tier for i in out], ["deep", "brief"])  # self not demoted by itself
        self.assertEqual(demoted, {2})


if __name__ == "__main__":
    unittest.main()
