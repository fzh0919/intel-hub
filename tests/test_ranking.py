"""Offline tests for the editor-desk ranking rules and their settings."""

from __future__ import annotations

import unittest
from typing import Any

import yaml
from pydantic import ValidationError

from src.common.topics import DEFAULT_TOPICS, TopicConfig, configure_topics
from src.config import PipelineConfig, RankingConfig, RankingWeights
from src.engine.ranking import (
    HOUR_MS,
    DeskEvent,
    Placed,
    effective_weights,
    evening_pick,
    morning_pick,
    rank,
    trim_candidates,
)

NOW = 1_800_000_000_000
WEIGHTS = RankingWeights()


def event(lead: int = 1, *, hours: float = 1, **changes: Any) -> DeskEvent:
    values: dict[str, Any] = {
        "entry_ids": (lead,), "fact": "f", "theme": "", "world": 1, "reader": 1, "interest": 1,
        "novelty": 1, "basis": "fact", "topic": "headlines", "newest_ms": NOW - int(hours * HOUR_MS),
    }
    return DeskEvent(**{**values, **changes})


def one(**changes: Any) -> Placed:
    return rank([event(**changes)], WEIGHTS, now_ms=NOW)[0]


def placed(lead: int, score: float, *, hot: bool = False, **changes: Any) -> Placed:
    return Placed(event=event(lead, **changes), base=score, factor=1.0, score=score, hot=hot)


def row(ident: int, score: int, hours: float, source: str = "a") -> dict[str, Any]:
    return {"id": ident, "source_id": source, "importance_score": score,
            "published_at_ms": NOW - int(hours * HOUR_MS)}


def kept(rows: list[dict[str, Any]], limit: int = 300) -> set[int]:
    return {r["id"] for r in trim_candidates(rows, now_ms=NOW, limit=limit)}


class ConfigTests(unittest.TestCase):
    def test_defaults_are_off_and_neutral(self) -> None:
        cfg = PipelineConfig()
        self.assertEqual((cfg.editor_desk, cfg.ranking.reader_region, cfg.ranking.interests), ("off", "", ""))
        self.assertEqual(cfg.ranking.weights, RankingWeights(world=35, reader=25, interest=25, novelty=15))

    def test_bare_yaml_switch_is_accepted(self) -> None:
        for word, expected in (("on", "on"), ("off", "off"), ('"on"', "on")):
            cfg = PipelineConfig.model_validate(yaml.safe_load(f"editor_desk: {word}"))
            self.assertEqual(cfg.editor_desk, expected)
        with self.assertRaises(ValidationError):
            PipelineConfig.model_validate({"editor_desk": "shadow"})

    def test_bad_ranking_settings_fail(self) -> None:
        for bad in ({"weights": {"world": -1}}, {"weights": {"world": 0, "reader": 0, "interest": 0, "novelty": 0}},
                    {"weights": {"wrold": 1}}, {"interests": "x" * 301}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                RankingConfig.model_validate(bad)
        self.assertEqual(RankingConfig(reader_region="  north  ").reader_region, "north")

    def test_empty_dimensions_spread_their_weight(self) -> None:
        full = effective_weights(RankingConfig(reader_region="r", interests="i"))
        self.assertEqual(full, WEIGHTS)
        bare = effective_weights(RankingConfig())
        self.assertEqual((bare.reader, bare.interest), (0, 0))
        self.assertAlmostEqual(bare.world, 70)
        self.assertAlmostEqual(bare.novelty, 30)
        no_region = effective_weights(RankingConfig(interests="i"))
        self.assertAlmostEqual(no_region.world, 35 * 100 / 75)
        only_unused = RankingWeights(world=0, reader=50, interest=50, novelty=0)
        self.assertAlmostEqual(effective_weights(RankingConfig(weights=only_unused)).world, 70)


class TrimTests(unittest.TestCase):
    def test_age_boundaries(self) -> None:
        rows = [row(1, 7, 24), row(2, 7, 24.01), row(3, 8, 48), row(4, 8, 72), row(5, 10, 72.01)]
        self.assertEqual(kept(rows), {1, 3, 4})

    def test_over_limit_drops_oldest_tiers_first(self) -> None:
        rows = [row(1, 7, 1), row(2, 8, 30), row(3, 8, 60), row(4, 9, 70)]
        self.assertEqual(kept(rows, 4), {1, 2, 3, 4})
        self.assertEqual(kept(rows, 3), {1, 2, 4})
        self.assertEqual(kept(rows, 2), {1, 4})
        self.assertEqual(kept(rows, 0), {4})

    def test_fresh_reports_are_balanced_by_source(self) -> None:
        rows = [row(1, 8, 9, "a"), row(2, 7, 1, "a"), row(3, 7, 2, "a"), row(4, 7, 3, "a"), row(5, 7, 5, "b")]
        self.assertEqual(kept(rows, 3), {1, 2, 5})

    def test_more_than_the_default_limit(self) -> None:
        rows = [row(i, 7, 1 + i / 100, f"s{i % 3}") for i in range(320)] + [row(900, 8, 50)]
        result = trim_candidates(rows, now_ms=NOW)
        self.assertEqual(len(result), 300)
        self.assertNotIn(900, {r["id"] for r in result})
        self.assertEqual(result, trim_candidates(rows[::-1], now_ms=NOW))


class ScoreTests(unittest.TestCase):
    def test_weighted_sum_bonuses_and_follow(self) -> None:
        self.assertAlmostEqual(one().base, 100 / 3)
        self.assertAlmostEqual(one(publishers=3).base, 100 / 3 + 4)
        self.assertAlmostEqual(one(publishers=9).base, 100 / 3 + 6)
        self.assertAlmostEqual(one(followed=True).base, 100 / 3 + 10)
        self.assertAlmostEqual(one(fallback_score=50, publishers=2).base, 52)

    def test_floors(self) -> None:
        quiet = {"reader": 0, "interest": 0}
        self.assertEqual(one(world=3, novelty=1, **quiet).base, 70)
        self.assertEqual(one(world=2, novelty=2, **quiet).base, 37)
        self.assertLess(one(world=2, novelty=1, **quiet).base, 37)
        self.assertEqual(one(world=3, novelty=1, hours=24, **quiet).base, 70)
        self.assertLess(one(world=3, novelty=1, hours=24.01, **quiet).base, 70)
        for basis in ("opinion", "rumour"):
            self.assertLess(one(world=3, novelty=1, basis=basis, **quiet).base, 70)

    def test_hot_variants(self) -> None:
        self.assertTrue(one(world=3, novelty=2).hot)
        self.assertTrue(one(reader=3, novelty=2).hot)
        self.assertTrue(one(world=2, novelty=2, publishers=4).hot)
        self.assertFalse(one(world=2, novelty=2, publishers=3).hot)
        self.assertFalse(one(world=3, novelty=1).hot)
        self.assertFalse(one(world=3, novelty=2, basis="rumour").hot)
        self.assertFalse(one(world=3, novelty=2, hours=25).hot)
        no_region = effective_weights(RankingConfig())
        self.assertFalse(rank([event(reader=3, novelty=2)], no_region, now_ms=NOW)[0].hot)

    def test_age_and_basis_factors(self) -> None:
        for hours, factor in ((24, 1.0), (24.01, 0.8), (48, 0.8), (48.01, 0.6), (72, 0.6)):
            self.assertAlmostEqual(one(hours=hours).factor, factor, msg=str(hours))
        self.assertAlmostEqual(one(basis="claim").factor, 0.9)
        self.assertAlmostEqual(one(basis="claim", publishers=2).factor, 1.0)
        self.assertAlmostEqual(one(basis="opinion").factor, 0.75)
        self.assertAlmostEqual(one(basis="rumour").factor, 0.65)

    def test_theme_decay_and_hot_exemption(self) -> None:
        events = [event(i, theme="Trade") for i in range(1, 7)]
        factors = [p.factor for p in rank(events, WEIGHTS, now_ms=NOW)]
        for got, want in zip(factors, (1.0, 1.0, 0.7, 0.55, 0.55, 0.55), strict=True):
            self.assertAlmostEqual(got, want)
        hot = event(9, theme="trade ", world=3, novelty=2)
        ranked = rank([*events[:2], hot], WEIGHTS, now_ms=NOW)
        self.assertEqual((ranked[0].event.lead_id, ranked[0].factor), (9, 1.0))
        self.assertAlmostEqual(ranked[2].factor, 0.7)  # a hot event still counts towards its theme

    def test_decay_reorders_and_empty_theme_is_no_group(self) -> None:
        same = [event(i, theme="t", interest=2) for i in (1, 2, 3)]
        order = [p.event.lead_id for p in rank([*same, event(4, theme="u")], WEIGHTS, now_ms=NOW)]
        self.assertEqual(order, [1, 2, 4, 3])
        self.assertEqual({p.factor for p in rank([event(i) for i in range(5)], WEIGHTS, now_ms=NOW)}, {1.0})

    def test_opinion_has_no_discount_floor(self) -> None:
        events = [event(i, theme="t", hours=50, basis="opinion") for i in range(1, 6)]
        self.assertAlmostEqual(rank(events, WEIGHTS, now_ms=NOW)[-1].factor, 0.6 * 0.75 * 0.35)

    def test_ties_are_deterministic(self) -> None:
        events = [event(5), event(3), event(4, hours=0.5), event(6, publishers=2, fallback_score=100 / 3 - 2)]
        forward = [p.event.lead_id for p in rank(events, WEIGHTS, now_ms=NOW)]
        self.assertEqual(forward, [p.event.lead_id for p in rank(events[::-1], WEIGHTS, now_ms=NOW)])
        self.assertEqual(forward, [6, 4, 3, 5])


class PickTests(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(configure_topics, DEFAULT_TOPICS)

    def test_morning_line_and_cap(self) -> None:
        self.assertEqual(len(morning_pick([placed(1, 32), placed(2, 31.9)])), 1)
        self.assertEqual(len(morning_pick([placed(i, 90) for i in range(20)])), 14)
        self.assertEqual(morning_pick([placed(1, 10)]), [])

    def test_deep_and_brief_caps(self) -> None:
        deep, brief = evening_pick([placed(i, 90 - i) for i in range(25)], force_brief=())
        self.assertEqual((len(deep), len(brief)), (8, 10))

    def test_hot_events_extend_deep_to_ten(self) -> None:
        items = [placed(i, 90 - i, hot=i >= 8) for i in range(12)]
        self.assertEqual(len(evening_pick(items, force_brief=())[0]), 10)
        items = [placed(i, 90 - i, hot=i == 11) for i in range(12)]
        deep = evening_pick(items, force_brief=())[0]
        self.assertEqual([p.event.lead_id for p in deep], [*range(8), 11])

    def test_quiet_day_fills_from_a_lower_line(self) -> None:
        items = [placed(1, 45), placed(2, 41), placed(3, 37), placed(4, 36.9), placed(5, 30), placed(6, 29.9)]
        deep, brief = evening_pick(items, force_brief=())
        self.assertEqual([p.event.lead_id for p in deep], [1, 2, 3])
        self.assertEqual([p.event.lead_id for p in brief], [4, 5])
        self.assertEqual(len(evening_pick([placed(1, 36)], force_brief=())[0]), 0)
        self.assertEqual(len(evening_pick([placed(i, 38) for i in range(6)], force_brief=())[0]), 4)

    def test_hot_events_are_deep_from_a_lower_line(self) -> None:
        items = [*(placed(i, 60 - i) for i in range(3)), placed(3, 42), placed(4, 41), placed(5, 40, hot=True)]
        deep, brief = evening_pick(items, force_brief=())
        self.assertEqual([p.event.lead_id for p in deep], [0, 1, 2, 3, 5])
        self.assertEqual([p.event.lead_id for p in brief], [4])

    def test_muted_and_forced_are_never_deep(self) -> None:
        items = [placed(1, 90, muted=True), placed(2, 80), placed(3, 70)]
        deep, brief = evening_pick(items, force_brief={2})
        self.assertEqual([p.event.lead_id for p in deep], [3])
        self.assertEqual([p.event.lead_id for p in brief], [1, 2])

    def test_user_topic_cap_covers_deep_and_brief(self) -> None:
        configure_topics([TopicConfig(key="headlines", label_zh="a", label_en="a", scope="headlines"),
                          TopicConfig(key="finance", label_zh="b", label_en="b", scope="finance", max_stories=2)])
        items = [placed(i, 90 - i, topic="finance") for i in range(5)] + [placed(9, 35)]
        deep, brief = evening_pick(items, force_brief=())
        self.assertEqual([p.event.lead_id for p in [*deep, *brief]], [0, 1, 9])
        self.assertEqual(len(morning_pick(items)), 3)


if __name__ == "__main__":
    unittest.main()
