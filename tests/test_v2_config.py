"""Offline tests that keep config.example.yaml valid: topics, schedule, balanced sources."""

from __future__ import annotations

import unittest
from pathlib import Path

from src.common.schemas import ACTIVE_TOPICS
from src.config import PipelineConfig, load_app_config
from src.version import PROMPT_VERSION

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / "config.example.yaml"

OLD_TOPIC_LITERALS = {"uk_life", "career", "general"}


class TestV2Config(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cfg = load_app_config(CONFIG_PATH)
        cls.enabled = [s for s in cls.cfg.sources if s.enabled]

    def test_retired_topics_removed_from_taxonomy_and_prompts(self) -> None:
        from typing import get_args

        from src.bot.commands import _coerce_topic as coerce_bot_topic
        from src.common.schemas import VALID_TOPICS, TopicType
        from src.pipeline.extractor import _coerce_topic as coerce_extract_topic
        from src.pipeline.prompts import _TOPICS_ENUM

        self.assertEqual(VALID_TOPICS, frozenset(ACTIVE_TOPICS))
        self.assertEqual(set(get_args(TopicType)), set(ACTIVE_TOPICS))
        for retired in OLD_TOPIC_LITERALS:
            self.assertNotIn(retired, _TOPICS_ENUM)
            self.assertNotIn(retired, VALID_TOPICS)
        self.assertEqual(coerce_extract_topic("general"), "headlines")
        self.assertEqual(coerce_bot_topic("uk_life"), "headlines")

    def test_enabled_sources_use_active_topics_only(self) -> None:
        for source in self.enabled:
            self.assertIn(
                source.topic_hint,
                ACTIVE_TOPICS,
                f"enabled source {source.source_id} has inactive topic_hint={source.topic_hint!r}",
            )
            self.assertNotIn(source.topic_hint, OLD_TOPIC_LITERALS)

    def test_every_active_topic_has_at_least_three_enabled_sources(self) -> None:
        counts = {topic: 0 for topic in ACTIVE_TOPICS}
        for source in self.enabled:
            counts[source.topic_hint] += 1
        for topic in ACTIVE_TOPICS:
            self.assertGreaterEqual(counts[topic], 3, f"topic {topic} only has {counts[topic]} sources")

    def test_schedule_and_briefing_pipeline_values(self) -> None:
        p = self.cfg.pipeline
        self.assertTrue(p.morning_brief_enabled)
        self.assertEqual(p.morning_brief_hour_uk, 7)
        self.assertEqual(p.morning_brief_minute_uk, 15)
        self.assertEqual(p.morning_window_hours, 16)
        self.assertEqual(p.daily_digest_hour_uk, 20)
        self.assertEqual(p.daily_digest_minute_uk, 0)
        self.assertEqual(p.weekly_review_weekday_uk, 6)
        self.assertEqual(p.weekly_review_hour_uk, 21)
        self.assertEqual(p.weekly_review_minute_uk, 30)
        self.assertEqual(p.prompt_version, PROMPT_VERSION)
        self.assertEqual(PipelineConfig().prompt_version, PROMPT_VERSION)

    def test_tavily_and_evening_story_budgets(self) -> None:
        p = self.cfg.pipeline
        self.assertEqual(p.triage_min_score, 7)
        self.assertEqual(p.digest_min_score, 6)
        self.assertEqual(p.morning_tavily_budget, 6)
        self.assertEqual(p.evening_tavily_budget, 44)
        self.assertEqual(p.evening_stories_per_topic_min, 0)
        self.assertEqual(p.evening_stories_per_topic_max, 3)
        self.assertEqual(p.evening_deep_max_total, 10)
        self.assertEqual(p.evening_brief_per_topic_max, 3)
        self.assertEqual(p.evening_max_total_stories, 20)
        self.assertEqual(p.evening_candidate_max_age_hours, 72)
        self.assertEqual(p.morning_max_total_stories, 16)
        self.assertEqual(p.evening_source_soft_cap, 4)
        self.assertEqual(p.evening_concurrency, 3)

    def test_enabled_rss_sources_have_https_urls(self) -> None:
        for source in self.enabled:
            if source.source_type != "rss":
                continue
            self.assertTrue(source.url, f"enabled rss source {source.source_id} has no url")
            self.assertTrue(
                source.url.startswith("https://"),
                f"enabled rss source {source.source_id} must use https: {source.url}",
            )

    def test_entity_aliases_cover_ecb_and_pboc(self) -> None:
        aliases = self.cfg.build_alias_lookup()
        for key in ("ecb", "欧洲央行"):
            self.assertEqual(aliases[key].canonical_id, "ECB")
        for key in ("pboc", "中国人民银行", "中国央行"):
            self.assertEqual(aliases[key].canonical_id, "PBOC")


if __name__ == "__main__":
    unittest.main()
