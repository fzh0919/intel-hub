"""Checks for scripts/prune_retired_topics.py (dry run, cited-row safety, apply)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from scripts.prune_retired_topics import apply_cleanup, plan_cleanup
from src.storage.db.schema import apply_schema

NOW = int(datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc).timestamp() * 1000)


def _add_entry(conn: sqlite3.Connection, idx: int, topic: str, *, digest_id: str | None = None) -> int:
    cur = conn.execute(
        """
        INSERT INTO raw_items (source_type, source_id, title, published_at_ms,
            ingested_at_ms, char_count, status, topic_hint)
        VALUES ('rss', ?, 't', ?, ?, 100, 'EXTRACTED', 'headlines')
        """,
        (f"src_{idx}", NOW, NOW),
    )
    raw_id = int(cur.lastrowid)
    cur = conn.execute(
        """
        INSERT INTO intel_entries (raw_item_id, topic, importance_score, stance, title_zh,
            summary_zh, entities_text, model_name, prompt_version, digest_id,
            published_at_ms, extracted_at_ms)
        VALUES (?, ?, 7, 'INFO', ?, 's', 'NVDA', 'm', 'v1', ?, ?, ?)
        """,
        (raw_id, topic, f"条目 {idx}", digest_id, NOW, NOW),
    )
    return int(cur.lastrowid)


class PruneRetiredTopicsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn = sqlite3.connect(Path(self._tmp.name) / "intel_hub.db")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.addCleanup(self.conn.close)
        apply_schema(self.conn)
        self.removable = [_add_entry(self.conn, i, topic) for i, topic in enumerate(("general", "career", "uk_life"))]
        self.keep = _add_entry(self.conn, 99, "career", digest_id="2026-12-07-pm")
        self.conn.execute(
            """
            INSERT INTO digest_runs (uk_date, window_start_ms, window_end_ms, item_count,
                digest_markdown, archive_path, status, created_at_ms)
            VALUES ('2026-12-07-pm', ?, ?, 1, 'md', '/tmp/x.md', 'SENT', ?)
            """,
            (NOW - 3600_000, NOW, NOW),
        )
        self.conn.execute(
            """
            INSERT INTO digest_stories (run_key, uk_date, edition, story_code, topic,
                headline, entry_ids_json, created_at_ms)
            VALUES ('2026-12-07-pm', '2026-12-07', 'evening', 'E1', 'headlines', 'h', ?, ?)
            """,
            (json.dumps([self.keep]), NOW),
        )
        self.conn.commit()

    def test_plan_excludes_cited_rows(self) -> None:
        plan = plan_cleanup(self.conn)
        self.assertEqual(sorted(row["id"] for row in plan["removable"]), sorted(self.removable))
        self.assertEqual([row["id"] for row in plan["kept_cited"]], [self.keep])

    def test_apply_deletes_only_planned_rows(self) -> None:
        plan = plan_cleanup(self.conn)
        result = apply_cleanup(self.conn, [int(r["id"]) for r in plan["removable"]], remap_raw_hints=True)
        self.assertEqual(result["deleted"], len(self.removable))
        left = {int(r["id"]) for r in self.conn.execute("SELECT id FROM intel_entries")}
        self.assertEqual(left, {self.keep})
        hints = {r["topic_hint"] for r in self.conn.execute("SELECT topic_hint FROM raw_items")}
        self.assertEqual(hints, {"headlines"})
        self.assertEqual(plan_cleanup(self.conn)["removable"], [])


if __name__ == "__main__":
    unittest.main()
