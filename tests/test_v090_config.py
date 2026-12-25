"""0.9.0: the time zone and the briefing sections come from the configuration."""

from __future__ import annotations

import unittest

from pydantic import ValidationError

from src.common.issue_clock import issue_time
from src.common.schemas import TriageResult
from src.common.time_utils import ms_to_uk_date, uk_local_ms
from src.common.topics import ACTIVE_TOPICS, DEFAULT_TOPICS, TOPIC_LABELS, topic_cap, topic_priority
from src.config import AppConfig, PipelineConfig
from src.pipeline.briefing_prompts import build_evening_selection_prompts, build_morning_plan_prompts
from src.pipeline.html_renderer import render_morning_html
from src.pipeline.prompts import build_triage_prompts

ENERGY = {"key": "energy", "label_zh": "能源", "label_en": "Energy", "scope": "oil and gas", "max_stories": 2}


class ConfiguredCase(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(AppConfig().activate)

    @staticmethod
    def activate(**values: object) -> AppConfig:
        config = AppConfig.model_validate(values)
        config.activate()
        return config


class TimeZoneTests(ConfiguredCase):
    def test_default_stays_london(self) -> None:
        self.activate()
        self.assertEqual((issue_time("am"), issue_time("evening")), ("07:15 UK", "20:00 UK"))

    def test_paris_slots_fire_at_the_same_moment_as_the_london_defaults(self) -> None:
        for day in ("2026-01-10", "2026-07-10", "2026-03-29", "2026-10-25"):
            with self.subTest(day=day):
                self.activate()
                london = uk_local_ms(day, 7, 15), uk_local_ms(day, 20, 0)
                self.activate(pipeline={"time_zone": "Europe/Paris"})
                self.assertEqual((uk_local_ms(day, 8, 15), uk_local_ms(day, 21, 0)), london)

    def test_issue_date_and_label_follow_the_zone(self) -> None:
        self.activate(pipeline={"time_zone": "Asia/Shanghai", "daily_digest_hour": 21, "daily_digest_minute": 30})
        self.assertEqual(issue_time("evening"), "21:30 Shanghai")
        self.assertEqual(ms_to_uk_date(uk_local_ms("2026-12-25", 0, 5)), "2026-12-25")
        _, user = build_morning_plan_prompts(uk_date="2026-12-25", by_topic={})
        self.assertIn("07:15 Shanghai Morning Brief", user)
        page = render_morning_html(
            run_key="2026-12-25-am", target_date="2026-12-25", sections=[], stories=[], entries_by_id={},
            funnel_stats=None, font_css="")
        self.assertIn("07:15 Shanghai", page)

    def test_bad_zone_and_doubled_names_are_rejected(self) -> None:
        for values in ({"time_zone": "Paris"}, {"daily_digest_hour": 20, "daily_digest_hour_uk": 21}):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                PipelineConfig.model_validate(values)


class TopicTests(ConfiguredCase):
    def test_a_fifth_topic_needs_only_configuration(self) -> None:
        self.activate(topics=[*(t.model_dump() for t in DEFAULT_TOPICS), ENERGY])
        self.assertEqual(TriageResult(keep=True, importance_score=7, topic="energy", reason="x").topic, "energy")
        self.assertEqual(TOPIC_LABELS["energy"], "能源")
        self.assertEqual(topic_priority()[-1], "headlines")
        self.assertEqual((topic_cap("energy", 5), topic_cap("finance", 5)), (2, 5))
        system, user = build_triage_prompts(title="t", author=None, topic_hint="energy", sampled_text="body")
        self.assertIn("tech_ai|energy", system)
        self.assertIn("energy = oil and gas", user)
        _, plan = build_evening_selection_prompts(uk_date="2026-12-25", by_topic={}, morning_stories=[])
        self.assertIn("(headlines, politics, finance, tech_ai, energy)", plan)

    def test_unknown_topic_is_rejected_and_defaults_keep_their_prompt(self) -> None:
        self.activate()
        with self.assertRaises(ValidationError):
            TriageResult(keep=True, importance_score=7, topic="energy", reason="x")
        _, user = build_triage_prompts(title="t", author=None, topic_hint="finance", sampled_text="body")
        self.assertIn("personal headlines / US-UK-EU-China politics / finance / AI-internet intelligence hub", user)
        self.assertNotIn("Topics:", user)

    def test_invalid_topic_lists(self) -> None:
        headlines = DEFAULT_TOPICS[0].model_dump()
        too_many = [headlines, *({**ENERGY, "key": f"t{i}"} for i in range(1, 9))]
        for topics in ([], [ENERGY], [headlines, headlines], too_many, [headlines, {**ENERGY, "key": "Bad Key"}]):
            with self.subTest(count=len(topics)), self.assertRaises(ValidationError):
                AppConfig.model_validate({"topics": topics})
        self.assertEqual(len(ACTIVE_TOPICS), 4)


if __name__ == "__main__":
    unittest.main()
