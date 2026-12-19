"""Offline tests for the v0.5.0 foundation: schema, repos, config and stage wiring."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx

from src.common.schemas import (
    EveningStoryPlanItem,
    IntelExtractionResult,
    MorningPlan,
    MorningPlanItem,
    NormalizedEntity,
)
from src.config import EnvSettings, PipelineConfig
from src.engine.rate_limiter import RateLimiter
from src.pipeline.llm_client import LLMClient
from src.storage.db.core import IntelDatabase
from src.storage.db.entity_repo import EntityRepo
from src.storage.db.intel_repo import IntelRepo
from src.storage.db.raw_repo import RawRepo
from src.storage.db.schema import apply_schema, ensure_columns
from src.storage.db.story_repo import StoryRepo

_BASE_MS = 1_796_540_000_000


def _entity(name: str, canonical: str) -> NormalizedEntity:
    return NormalizedEntity(
        entity_type="COMPANY", canonical_id=canonical, display_name=name, sentiment="NEUTRAL", confidence=0.9
    )


async def _noop_sleep(_: float) -> None:
    return None


class ConfigAndStageTests(unittest.IsolatedAsyncioTestCase):
    def test_pipeline_config_defaults_and_bounds(self) -> None:
        p = PipelineConfig()
        self.assertEqual(p.evening_stories_per_topic_min, 0)
        self.assertEqual(p.evening_candidate_max_age_hours, 72)
        self.assertEqual(p.morning_max_total_stories, 16)
        with self.assertRaises(ValueError):
            PipelineConfig(evening_stories_per_topic_min=6)
        with self.assertRaises(ValueError):
            PipelineConfig(evening_candidate_max_age_hours=11)
        with self.assertRaises(ValueError):
            PipelineConfig(morning_max_total_stories=21)
        with self.assertRaises(ValueError):
            PipelineConfig(evening_stories_per_topic_min=3, evening_stories_per_topic_max=2)

    def test_morning_plan_schema_and_truncation(self) -> None:
        item = MorningPlanItem(
            topic="finance",
            entry_ids=list(range(1, 15)),
            headline_hint="H" * 200,
            storyline_key="K" * 100,
            follow_up_of="2026-12-18-pm:E6",
            major_turn=True,
        )
        self.assertEqual(len(item.entry_ids), 10)
        self.assertEqual(len(item.headline_hint), 160)
        self.assertEqual(len(item.storyline_key), 80)
        self.assertTrue(item.major_turn)

        stories = [item.model_dump() for _ in range(35)]
        plan = MorningPlan.model_validate({"stories": stories})
        self.assertEqual(len(plan.stories), 30)

        evening = EveningStoryPlanItem(
            topic="tech_ai",
            headline_hint="Hint",
            follow_up_of="2026-12-18-pm:E1",
            major_turn=True,
        )
        self.assertEqual(evening.follow_up_of, "2026-12-18-pm:E1")
        self.assertTrue(evening.major_turn)
        self.assertEqual(
            EveningStoryPlanItem(
                topic="tech_ai", headline_hint="Hint", follow_up_of="x" * 80
            ).follow_up_of,
            "x" * 60,
        )
        self.assertEqual(evening.model_dump().get("follow_up_of"), "2026-12-18-pm:E1")

    async def test_rate_limiter_and_llm_client_register_morning_plan(self) -> None:
        class _DigestRepo:
            async def get_usage_since(self, _since_ms: int) -> dict[str, int]:
                return {"requests": 0, "total_tokens": 0}

        limiter = RateLimiter(
            _DigestRepo(), max_rpm=30, daily_request_budget=100, daily_token_budget=100_000,
            sleep_fn=_noop_sleep,
        )
        lease = await limiter.acquire("morning_plan", est_tokens=1000)
        await limiter.release(lease)

        settings = EnvSettings(
            _env_file=None,
            LLM_API_KEY="sk-test-valid-key-1234567890",
            LLM_BASE_URL="https://llm.example.com/v1",
            LLM_MODEL="worker-model",
            LLM_SYNTHESIS_MODEL="synth-model",
            TELEGRAM_BOT_TOKEN="123456:ABCDEF_valid_bot_token",
            TELEGRAM_CHAT_ID=123456789,
            INTEL_INGEST_TOKEN="i" * 36,
            INTEL_READ_TOKEN="r" * 36,
        )
        client = LLMClient(
            settings,
            limiter,
            _DigestRepo(),
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
            sleep_fn=_noop_sleep,
        )
        try:
            self.assertEqual(client._model_for("morning_plan"), "synth-model")
            self.assertEqual(client._timeout_for("morning_plan").read, 240.0)
        finally:
            await client.close()


class FoundationStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = IntelDatabase(self.root / "intel_hub.db")
        await self.db.init()
        self.story_repo = StoryRepo(self.db)
        self.entity_repo = EntityRepo(self.db)
        self.raw_repo = RawRepo(self.db)
        self.intel_repo = IntelRepo(self.db)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    async def _insert_entry(
        self,
        idx: int,
        *,
        topic: str = "tech_ai",
        published_at_ms: int | None = None,
        entities: list[NormalizedEntity] | None = None,
    ) -> int:
        published = published_at_ms if published_at_ms is not None else _BASE_MS + idx
        raw_id = await self.raw_repo.insert_raw(
            source_type="rss",
            source_id="rss_foundation",
            external_id=f"found_{idx}",
            url=f"https://example.com/found/{idx}",
            canonical_url_hash=f"url_found_{idx}",
            content_hash=f"ch_found_{idx}",
            topic_hint=topic,
            title=f"Foundation item {idx}",
            published_at_ms=published,
            ingested_at_ms=published,
            raw_text=f"Foundation body {idx} " * 10,
        )
        return await self.intel_repo.insert_extraction(
            raw_item_id=raw_id,
            extraction=IntelExtractionResult(
                topic=topic,
                importance_score=8,
                stance="INFO",
                title_zh=f"基础条目 {idx}",
                summary_zh="用于验证 v0.5.0 基础查询。",
            ),
            entities=entities or [],
            model_name="test-model",
            prompt_version="v1",
            published_at_ms=published,
            extracted_at_ms=published + 1000,
        )

    def test_legacy_digest_stories_migration_is_idempotent(self) -> None:
        legacy_path = self.root / "legacy_stories.db"
        conn = sqlite3.connect(legacy_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            apply_schema(conn)
            conn.execute("ALTER TABLE digest_stories DROP COLUMN follow_up_of")
            conn.execute("ALTER TABLE digest_stories DROP COLUMN major_turn")
            cols = {row[1] for row in conn.execute("PRAGMA table_info(digest_stories)").fetchall()}
            self.assertNotIn("follow_up_of", cols)
            ensure_columns(conn)
            ensure_columns(conn)
            cols = {row[1] for row in conn.execute("PRAGMA table_info(digest_stories)").fetchall()}
            self.assertIn("follow_up_of", cols)
            self.assertIn("major_turn", cols)
        finally:
            conn.close()

    async def test_story_repo_reads_and_writes_follow_up_fields(self) -> None:
        await self.story_repo.replace_run_stories(
            "2026-12-07-am",
            "2026-12-07",
            "morning",
            [
                {
                    "story_code": "M1",
                    "topic": "finance",
                    "headline": "Follow-up story",
                    "facts_text": "Facts " * 100,
                    "entry_ids": [1],
                    "follow_up_of": "2026-12-06-pm:E6",
                    "major_turn": True,
                },
                {"story_code": "M2", "topic": "tech_ai", "headline": "Plain story", "entry_ids": [2]},
            ],
            created_at_ms=_BASE_MS,
        )
        rows = await self.story_repo.list_stories_for_run("2026-12-07-am")
        self.assertEqual(rows[0]["follow_up_of"], "2026-12-06-pm:E6")
        self.assertTrue(rows[0]["major_turn"])
        self.assertEqual(rows[1]["follow_up_of"], "")
        self.assertFalse(rows[1]["major_turn"])

        fetched = await self.story_repo.get_story_by_ref("2026-12-07-am:M1")
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual(fetched["headline"], "Follow-up story")
        self.assertTrue(fetched["major_turn"])
        self.assertIsNone(await self.story_repo.get_story_by_ref("bad-ref"))
        self.assertIsNone(await self.story_repo.get_story_by_ref("2026-12-07-am:E99"))

    async def test_reported_memory_refs_facts_truncation_and_entity_frequency(self) -> None:
        e1 = await self._insert_entry(
            1,
            entities=[
                _entity("Alpha", "A1"),
                _entity("Beta", "B1"),
                _entity("Gamma", "C1"),
                _entity("Delta", "D1"),
            ],
        )
        e2 = await self._insert_entry(
            2,
            entities=[
                _entity("Alpha", "A1"),
                _entity("Beta", "B1"),
                _entity("Epsilon", "E1"),
                _entity("Zeta", "F1"),
                _entity("Eta", "G1"),
            ],
        )
        await self.story_repo.replace_run_stories(
            "2026-12-07-pm",
            "2026-12-07",
            "evening",
            [
                {
                    "story_code": "E1",
                    "topic": "finance",
                    "headline": "Memory story",
                    "facts_text": "x" * 260,
                    "storyline_key": "line-e1",
                    "entry_ids": [e1, e2],
                }
            ],
            created_at_ms=_BASE_MS,
        )
        memory = await self.story_repo.build_reported_memory(
            ["2026-12-07-pm", "2026-12-07-am"], self.entity_repo
        )
        self.assertEqual(len(memory), 1)
        item = memory[0]
        self.assertEqual(item["ref"], "2026-12-07-pm:E1")
        self.assertEqual(len(item["facts_text"]), 200)
        self.assertEqual(item["storyline_key"], "line-e1")
        self.assertEqual(item["created_at_ms"], _BASE_MS)
        self.assertEqual(
            item["entities"], ["Alpha", "Beta", "Delta", "Epsilon", "Eta", "Gamma"]
        )

        empty = await self.entity_repo.list_entities_for_entries([])
        self.assertEqual(empty, {})
        loaded = await self.entity_repo.list_entities_for_entries([e1])
        self.assertEqual({row["display_name"] for row in loaded[e1]}, {"Alpha", "Beta", "Gamma", "Delta"})

    async def test_exclude_claimed_and_max_age_queries(self) -> None:
        now_ms = _BASE_MS + 10_000_000
        old_entry = await self._insert_entry(1, published_at_ms=now_ms - 100_000_000)
        fresh_claimed = await self._insert_entry(2, published_at_ms=now_ms - 1000)
        fresh_open = await self._insert_entry(3, published_at_ms=now_ms - 2000)
        async with self.db.write_tx() as conn:
            conn.execute(
                "UPDATE intel_entries SET digest_id = ? WHERE id = ?",
                ("2026-12-07-pm", fresh_claimed),
            )

        all_recent = await self.intel_repo.fetch_recent_by_topic(
            since_ms=now_ms - 100_000_000, min_score=6, limit_per_topic=10
        )
        self.assertEqual({row["id"] for row in all_recent["tech_ai"]}, {old_entry, fresh_claimed, fresh_open})
        unclaimed = await self.intel_repo.fetch_recent_by_topic(
            since_ms=now_ms - 100_000_000, min_score=6, limit_per_topic=10, exclude_claimed=True
        )
        self.assertEqual({row["id"] for row in unclaimed["tech_ai"]}, {old_entry, fresh_open})

        bounded = await self.intel_repo.fetch_unassigned_for_digest(
            min_score=6, limit_per_topic=10, max_age_ms=86_400_000, now_ms=now_ms
        )
        self.assertEqual([row["id"] for row in bounded["tech_ai"]], [fresh_open])
        unbounded = await self.intel_repo.fetch_unassigned_for_digest(min_score=6, limit_per_topic=10)
        self.assertEqual({row["id"] for row in unbounded["tech_ai"]}, {old_entry, fresh_open})
        with self.assertRaises(ValueError):
            await self.intel_repo.fetch_unassigned_for_digest(min_score=6, max_age_ms=-1, now_ms=now_ms)


if __name__ == "__main__":
    unittest.main()
