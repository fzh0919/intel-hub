"""Offline tests for digest_stories StoryRepo plus digest edition/claim behavior (L1)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.common.schemas import IntelExtractionResult
from src.common.topics import TOPIC_FALLBACK
from src.common.time_utils import parse_datetime_to_ms
from src.storage.db.core import IntelDatabase
from src.storage.db.digest_repo import DigestRepo
from src.storage.db.intel_repo import IntelRepo
from src.storage.db.raw_repo import RawRepo
from src.storage.db.story_repo import StoryRepo

_BASE_MS = parse_datetime_to_ms("2026-12-07T06:00:00Z")
assert _BASE_MS is not None


def _story(code: str, *, topic: str = "tech_ai", upgraded: bool = False) -> dict:
    return {
        "story_code": code,
        "topic": topic,
        "storyline_key": f"line-{code.lower()}",
        "headline": f"Headline {code}",
        "verified_facts": f"Facts {code}",
        "perspectives": f"Perspectives {code}",
        "community_and_experts": f"Community {code}",
        "entry_ids": [int(code[1:]) + 100],
        "web_sources": [{"title": f"Source {code}", "url": f"https://example.com/{code.lower()}"}],
        "upgraded_from_morning": upgraded,
    }


class TestStoryRepo(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = IntelDatabase(self.root / "intel_hub.db")
        await self.db.init()
        self.story_repo = StoryRepo(self.db)
        self.digest_repo = DigestRepo(self.db)
        self.intel_repo = IntelRepo(self.db)
        self.raw_repo = RawRepo(self.db)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    async def test_replace_run_stories_and_hydration(self) -> None:
        count = await self.story_repo.replace_run_stories(
            "2026-12-07-pm",
            "2026-12-07",
            "evening",
            [_story("E1"), _story("E2", topic="finance", upgraded=True)],
            created_at_ms=_BASE_MS,
        )
        self.assertEqual(count, 2)
        rows = await self.story_repo.list_stories_for_run("2026-12-07-pm")
        self.assertEqual([r["story_code"] for r in rows], ["E1", "E2"])
        self.assertEqual(rows[0]["entry_ids"], [101])
        self.assertEqual(rows[0]["web_sources"][0]["url"], "https://example.com/e1")
        self.assertFalse(rows[0]["upgraded_from_morning"])
        self.assertTrue(rows[1]["upgraded_from_morning"])
        self.assertEqual(rows[1]["facts_text"], "Facts E2")
        self.assertEqual(rows[1]["community_text"], "Community E2")

        # Replacing a run is idempotent and removes stale story rows.
        replaced = await self.story_repo.replace_run_stories(
            "2026-12-07-pm", "2026-12-07", "evening", [_story("E3")], created_at_ms=_BASE_MS + 1000
        )
        self.assertEqual(replaced, 1)
        rows = await self.story_repo.list_stories_for_run("2026-12-07-pm")
        self.assertEqual([r["story_code"] for r in rows], ["E3"])

    async def test_enrichment_queries_round_trip_and_topic_fallback(self) -> None:
        story = _story("E1")
        story.update(
            {
                "fact_query": "site:reuters.com event facts",
                "community_query": "reddit hacker news discussion",
                "expert_query": "analyst expert breakdown",
                "enrichment_stats": {"comments": 5, "sources": 2},
            }
        )
        fallback = _story("E2")
        fallback["topic"] = ""
        count = await self.story_repo.replace_run_stories(
            "2026-12-07-pm",
            "2026-12-07",
            "evening",
            [story, fallback],
            created_at_ms=_BASE_MS,
        )
        self.assertEqual(count, 2)
        rows = await self.story_repo.list_stories_for_run("2026-12-07-pm")
        self.assertEqual(rows[0]["fact_query"], "site:reuters.com event facts")
        self.assertEqual(rows[0]["community_query"], "reddit hacker news discussion")
        self.assertEqual(rows[0]["expert_query"], "analyst expert breakdown")
        self.assertEqual(rows[0]["enrichment_stats"], {"comments": 5, "sources": 2})
        self.assertEqual(rows[1]["topic"], TOPIC_FALLBACK)

        # Missing enrichment fields hydrate to safe defaults.
        await self.story_repo.replace_run_stories(
            "2026-12-07-pm", "2026-12-07", "evening", [_story("E3")], created_at_ms=_BASE_MS + 1000
        )
        default_row = (await self.story_repo.list_stories_for_run("2026-12-07-pm"))[0]
        self.assertEqual(default_row["fact_query"], "")
        self.assertEqual(default_row["community_query"], "")
        self.assertEqual(default_row["expert_query"], "")
        self.assertEqual(default_row["enrichment_stats"], {})

        # Null or invalid enrichment JSON must not raise.
        async with self.db.write_tx() as conn:
            conn.execute(
                "UPDATE digest_stories SET enrichment_stats_json = ? WHERE run_key = ?",
                ("not-json", "2026-12-07-pm"),
            )
        invalid_row = (await self.story_repo.list_stories_for_run("2026-12-07-pm"))[0]
        self.assertEqual(invalid_row["enrichment_stats"], {})

    async def test_list_stories_for_run_orders_numerically(self) -> None:
        await self.story_repo.replace_run_stories(
            "2026-12-07-pm",
            "2026-12-07",
            "evening",
            [_story("E10"), _story("E2"), _story("E1")],
            created_at_ms=_BASE_MS,
        )
        rows = await self.story_repo.list_stories_for_run("2026-12-07-pm")
        self.assertEqual([r["story_code"] for r in rows], ["E1", "E2", "E10"])

    async def test_get_story_by_code_case_insensitive_and_newest(self) -> None:
        await self.story_repo.replace_run_stories(
            "2026-12-06-pm", "2026-12-06", "evening", [_story("E3")], created_at_ms=_BASE_MS
        )
        await self.story_repo.replace_run_stories(
            "2026-12-07-pm", "2026-12-07", "evening", [_story("E3")], created_at_ms=_BASE_MS + 86_400_000
        )
        newest = await self.story_repo.get_story_by_code("e3")
        self.assertIsNotNone(newest)
        assert newest is not None
        self.assertEqual(newest["run_key"], "2026-12-07-pm")

        targeted = await self.story_repo.get_story_by_code("E3", uk_date="2026-12-06")
        self.assertIsNotNone(targeted)
        assert targeted is not None
        self.assertEqual(targeted["run_key"], "2026-12-06-pm")
        self.assertIsNone(await self.story_repo.get_story_by_code("E99"))

    async def test_list_recent_stories_edition_filter(self) -> None:
        await self.story_repo.replace_run_stories(
            "2026-12-07-am", "2026-12-07", "morning", [_story("M1")], created_at_ms=_BASE_MS
        )
        await self.story_repo.replace_run_stories(
            "2026-12-07-pm", "2026-12-07", "evening", [_story("E1")], created_at_ms=_BASE_MS + 1000
        )
        evening = await self.story_repo.list_recent_stories(since_ms=_BASE_MS - 1, edition="evening")
        self.assertEqual([r["story_code"] for r in evening], ["E1"])
        recent = await self.story_repo.list_recent_stories(since_ms=_BASE_MS - 1, edition=None)
        self.assertEqual([r["story_code"] for r in recent], ["E1", "M1"])
        empty = await self.story_repo.list_recent_stories(since_ms=_BASE_MS + 10_000)
        self.assertEqual(empty, [])

    async def test_digest_claim_entries_toggle_and_edition_suffix(self) -> None:
        raw_id = await self.raw_repo.insert_raw(
            source_type="rss",
            source_id="rss_story",
            external_id="story_1",
            url="https://example.com/story1",
            canonical_url_hash="h_story_1",
            content_hash="c_story_1",
            topic_hint="tech_ai",
            title="Story one",
            published_at_ms=_BASE_MS,
            ingested_at_ms=_BASE_MS,
            raw_text="Story body " * 20,
        )
        entry_id = await self.intel_repo.insert_extraction(
            raw_item_id=raw_id,
            extraction=IntelExtractionResult(
                topic="tech_ai",
                importance_score=8,
                stance="INFO",
                title_zh="故事一",
                summary_zh="用于验证晨报不占用 digest_id。",
            ),
            entities=[],
            model_name="test-model",
            prompt_version="v2",
            published_at_ms=_BASE_MS,
            extracted_at_ms=_BASE_MS + 1000,
        )

        claimed = await self.digest_repo.commit_synthesized_digest(
            uk_date="2026-12-07-am",
            window_start_ms=_BASE_MS,
            window_end_ms=_BASE_MS,
            entry_ids=[entry_id],
            digest_markdown="# AM",
            archive_path="daily/2026-12-07-am.md",
            created_at_ms=_BASE_MS,
            claim_entries=False,
        )
        self.assertEqual(claimed, 0)
        unassigned = await self.intel_repo.fetch_unassigned_for_digest(min_score=6)
        self.assertEqual(unassigned["tech_ai"][0]["id"], entry_id)

        pending_am = await self.digest_repo.get_latest_unsent_digest("-am")
        self.assertIsNotNone(pending_am)
        assert pending_am is not None
        self.assertEqual(pending_am["uk_date"], "2026-12-07-am")
        self.assertIsNone(await self.digest_repo.get_latest_unsent_digest("-pm"))

        claimed_pm = await self.digest_repo.commit_synthesized_digest(
            uk_date="2026-12-07-pm",
            window_start_ms=_BASE_MS,
            window_end_ms=_BASE_MS,
            entry_ids=[entry_id],
            digest_markdown="# PM",
            archive_path="daily/2026-12-07-pm.md",
            created_at_ms=_BASE_MS + 1000,
        )
        self.assertEqual(claimed_pm, 1)
        self.assertEqual((await self.digest_repo.get_latest_unsent_digest("-pm"))["uk_date"], "2026-12-07-pm")
        self.assertEqual((await self.digest_repo.get_digest())["uk_date"], "2026-12-07-pm")

    async def test_get_entries_with_raw_preserves_requested_order(self) -> None:
        ids: list[int] = []
        for idx in range(3):
            raw_id = await self.raw_repo.insert_raw(
                source_type="rss",
                source_id="rss_batch",
                external_id=f"batch_{idx}",
                url=f"https://example.com/batch{idx}",
                canonical_url_hash=f"h_batch_{idx}",
                content_hash=f"c_batch_{idx}",
                topic_hint="finance",
                title=f"Batch raw {idx}",
                published_at_ms=_BASE_MS + idx,
                ingested_at_ms=_BASE_MS + idx,
                raw_text=f"Raw batch body {idx} " * 10,
            )
            ids.append(
                await self.intel_repo.insert_extraction(
                    raw_item_id=raw_id,
                    extraction=IntelExtractionResult(
                        topic="finance",
                        importance_score=7,
                        stance="INFO",
                        title_zh=f"批量条目 {idx}",
                        summary_zh="批量原文读取排序测试。",
                    ),
                    entities=[],
                    model_name="test-model",
                    prompt_version="v2",
                    published_at_ms=_BASE_MS + idx,
                    extracted_at_ms=_BASE_MS + idx + 1000,
                )
            )

        rows = await self.intel_repo.get_entries_with_raw([ids[2], ids[0], ids[2]])
        self.assertEqual([r["id"] for r in rows], [ids[2], ids[0]])
        self.assertEqual(rows[0]["raw_text"], "Raw batch body 2 " * 10)
        self.assertTrue(rows[0]["raw_title"].startswith("Batch raw 2"))
        self.assertEqual(await self.intel_repo.get_entries_with_raw([]), [])


if __name__ == "__main__":
    unittest.main()
