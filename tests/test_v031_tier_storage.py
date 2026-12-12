"""Tier persistence for digest_stories plus digest_stats tier summary (v0.3.1 T8)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from scripts.digest_stats import _render_markdown, build_report, open_read_only
from src.common.time_utils import parse_datetime_to_ms
from src.storage.db.core import IntelDatabase
from src.storage.db.schema import apply_schema
from src.storage.db.story_repo import StoryRepo

BASE_MS = parse_datetime_to_ms("2026-12-07T06:00:00Z")
assert BASE_MS is not None
NOW = int(datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc).timestamp() * 1000)


def _story(code: str, *, tier: str | None = None, entry_ids: list[int] | None = None) -> dict:
    story = {
        "story_code": code,
        "topic": "tech_ai",
        "storyline_key": f"line-{code.lower()}",
        "headline": f"Headline {code}",
        "facts_text": f"Brief facts {code} with enough body text.",
        "perspectives_text": "Perspectives",
        "entry_ids": entry_ids if entry_ids is not None else [101],
        "web_sources": [],
    }
    if tier is not None:
        story["tier"] = tier
    return story


class TierStorageTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = IntelDatabase(self.root / "intel_hub.db")
        await self.db.init()
        self.repo = StoryRepo(self.db)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    async def test_brief_tier_round_trips_with_facts_text(self) -> None:
        await self.repo.replace_run_stories(
            "2026-12-07-pm", "2026-12-07", "evening",
            [_story("E1", tier="brief")], created_at_ms=BASE_MS,
        )
        rows = await self.repo.list_stories_for_run("2026-12-07-pm")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tier"], "brief")
        self.assertTrue(rows[0]["facts_text"].strip())
        by_code = await self.repo.get_story_by_code("E1")
        assert by_code is not None
        self.assertEqual(by_code["tier"], "brief")

    async def test_list_recent_filters_by_tier_and_defaults_deep(self) -> None:
        await self.repo.replace_run_stories(
            "2026-12-07-pm", "2026-12-07", "evening",
            [_story("E1", tier="deep"), _story("E2", tier="brief"), _story("E3")],
            created_at_ms=BASE_MS,
        )
        deep = await self.repo.list_recent_stories(since_ms=BASE_MS - 1, tier="deep")
        self.assertEqual(sorted(r["story_code"] for r in deep), ["E1", "E3"])
        self.assertTrue(all(r["tier"] == "deep" for r in deep))
        brief = await self.repo.list_recent_stories(since_ms=BASE_MS - 1, tier="brief")
        self.assertEqual([r["story_code"] for r in brief], ["E2"])
        all_rows = await self.repo.list_recent_stories(since_ms=BASE_MS - 1)
        self.assertEqual(len(all_rows), 3)

    async def test_legacy_db_without_tier_column_reads_as_deep(self) -> None:
        await self.repo.replace_run_stories(
            "2026-12-07-pm", "2026-12-07", "evening",
            [_story("E1", tier="brief")], created_at_ms=BASE_MS,
        )
        async with self.db.write_tx() as conn:
            conn.execute("ALTER TABLE digest_stories DROP COLUMN tier")
        rows = await self.repo.list_stories_for_run("2026-12-07-pm")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tier"], "deep")
        self.assertTrue(rows[0]["facts_text"].strip())
        by_code = await self.repo.get_story_by_code("E1")
        assert by_code is not None
        self.assertEqual(by_code["tier"], "deep")
        recent = await self.repo.list_recent_stories(since_ms=BASE_MS - 1)
        self.assertEqual([r["tier"] for r in recent], ["deep"])


def _seed_stats_db(path: Path, *, brief_entry_ids: list[int]) -> None:
    conn = sqlite3.connect(path)
    try:
        apply_schema(conn)
        window_start, window_end = NOW - 6 * 3600_000, NOW
        conn.execute(
            """
            INSERT INTO digest_runs (uk_date, window_start_ms, window_end_ms, item_count,
                digest_markdown, archive_path, status, created_at_ms)
            VALUES ('2026-12-07-pm', ?, ?, 2, '# md', '/tmp/x.md', 'SENT', ?)
            """,
            (window_start, window_end, NOW),
        )
        cur = conn.execute(
            """
            INSERT INTO raw_items (source_type, source_id, title, published_at_ms,
                ingested_at_ms, char_count, status)
            VALUES ('rss', 'rss_a', 't', ?, ?, 100, 'EXTRACTED')
            """,
            (NOW, window_start + 1000),
        )
        raw_id = int(cur.lastrowid)
        cur = conn.execute(
            """
            INSERT INTO intel_entries (raw_item_id, topic, importance_score, stance, title_zh,
                summary_zh, model_name, prompt_version, digest_id, published_at_ms, extracted_at_ms)
            VALUES (?, 'finance', 8, 'neutral', 'title', 'summary', 'm', 'v3', NULL, ?, ?)
            """,
            (raw_id, NOW, window_start + 5000),
        )
        entry_id = int(cur.lastrowid)
        # brief_entry_ids uses -1 sentinel for "the seeded entry".
        resolved_brief = [entry_id if i == -1 else i for i in brief_entry_ids]
        for code, tier, ids in (("E1", "deep", []), ("E2", "brief", resolved_brief)):
            conn.execute(
                """
                INSERT INTO digest_stories (run_key, uk_date, edition, story_code, topic,
                    headline, tier, entry_ids_json, web_sources_json, created_at_ms)
                VALUES ('2026-12-07-pm', '2026-12-07', 'evening', ?, 'finance', 'h', ?, ?, '[]', ?)
                """,
                (code, tier, json.dumps(ids), NOW),
            )
        conn.commit()
    finally:
        conn.close()


class DigestStatsTierTest(unittest.TestCase):
    def _report(self, brief_entry_ids: list[int]) -> dict:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "stats.db"
        _seed_stats_db(path, brief_entry_ids=brief_entry_ids)
        conn = open_read_only(path)
        self.addCleanup(conn.close)
        return build_report(conn, now_ms=NOW)

    def test_empty_brief_entry_ids_does_not_blow_up(self) -> None:
        report = self._report([])
        self.assertEqual(report["tiers"], {"deep": 1, "brief": 1, "sources_in_brief": 0})
        rendered = _render_markdown(report)
        self.assertIn("brief 1", rendered)
        self.assertIn("分层 deep 1", rendered)

    def test_brief_sources_counted_from_entry_ids(self) -> None:
        report = self._report([-1])
        self.assertEqual(report["tiers"]["deep"], 1)
        self.assertEqual(report["tiers"]["brief"], 1)
        self.assertEqual(report["tiers"]["sources_in_brief"], 1)


if __name__ == "__main__":
    unittest.main()
