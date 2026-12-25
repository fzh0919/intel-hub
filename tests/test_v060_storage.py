"""Regression tests for entity ids, versioned migrations, backups and restore."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from src.common.entity_ids import canonical_entity_id
from src.common.schemas import EntityExtraction
from src.engine.entity_normalizer import EntityNormalizer
from src.storage.backup import (
    BackupError,
    backup_dir_for,
    create_daily_backup,
    list_backups,
    restore_backup,
)
from src.storage.db.core import IntelDatabase
from src.storage.db.digest_repo import DigestRepo
from src.storage.db.entity_repo import EntityRepo
from src.storage.db.migrations import LATEST_VERSION, current_version

_ENTITY_SQL = """INSERT INTO item_entities (intel_entry_id, entity_type, canonical_id, display_name,
    sentiment, confidence, importance_score, stance, published_at_ms)
    VALUES (?, ?, ?, ?, 'NEUTRAL', 0.9, 8, 'NEUTRAL', 1796550000000)"""


class EntityIdTests(unittest.TestCase):
    def test_different_chinese_names_stay_different(self) -> None:
        names = ["腾讯AI", "百度AI", "阿里AI"]
        found = EntityNormalizer().normalize(
            [EntityExtraction(name=name, entity_type="TECH", confidence=0.9) for name in names])
        self.assertEqual([ent.canonical_id for ent in found], ["腾讯AI", "百度AI", "阿里AI"])

    def test_ids_are_stable_and_shared_by_writes_and_lookups(self) -> None:
        for raw, expected in {
            "$nvda": "NVDA", "LON:BARC": "BARC.L", "Federal Reserve": "FEDERAL_RESERVE",
            "^gspc": "^GSPC", "btc=x": "BTC=X", "BRK.B": "BRK.B", "ＡＩ 芯片": "AI_芯片", "  ": "",
        }.items():
            self.assertEqual(canonical_entity_id(raw), expected)
            self.assertEqual(canonical_entity_id(expected), expected)


class UpgradeTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_0_5_1_database_opens_and_keeps_its_rows(self) -> None:
        layout = (Path(__file__).parent / "fixtures" / "schema_v0.5.1.sql").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "intel.db"
            with closing(sqlite3.connect(path)) as conn:
                conn.executescript(layout)
                conn.execute(
                    "INSERT INTO raw_items (id, source_type, source_id, external_id, title, topic_hint, content_hash,"
                    " published_at_ms, ingested_at_ms, char_count, status) VALUES (1, 'rss', 's', '1', 't', 'tech_ai',"
                    " 'h', 1796550000000, 1796550000000, 10, 'EXTRACTED')")
                conn.execute(
                    "INSERT INTO digest_runs (uk_date, window_start_ms, window_end_ms, item_count, digest_markdown,"
                    " archive_path, status, created_at_ms) VALUES ('2026-12-06-pm', 1, 2, 0, '# x', 'a.md', 'SENT', 3)")
                conn.execute(
                    "INSERT INTO weekly_reviews (week_key, item_count, review_markdown, archive_path, created_at_ms)"
                    " VALUES ('2026-W49', 1, '# w', 'w.md', 3)")
                conn.commit()
            db = IntelDatabase(path)
            await db.init()
            try:
                issue = await DigestRepo(db).get_digest("2026-12-06-pm")
                review = await DigestRepo(db).get_weekly_review("2026-W49")
                async with db.read_conn() as conn:
                    version = current_version(conn)
                    broken = conn.execute("PRAGMA foreign_key_check").fetchall()
            finally:
                await db.close()
        assert issue is not None and review is not None
        self.assertEqual((issue["status"], review["review_markdown"], version, broken), ("SENT", "# w", LATEST_VERSION, []))


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "intel.db"
        db = IntelDatabase(self.path)
        await db.init()
        async with db.write_tx() as conn:
            conn.execute("PRAGMA defer_foreign_keys=ON")
            for entry_id in (1, 2):
                conn.execute(
                    "INSERT INTO raw_items (id, source_type, source_id, external_id, title, topic_hint, content_hash,"
                    " published_at_ms, ingested_at_ms, char_count, status) VALUES (?, 'rss', 's', ?, 't', 'tech_ai', ?,"
                    " 1796550000000, 1796550000000, 10, 'EXTRACTED')", (entry_id, str(entry_id), f"h{entry_id}"))
                conn.execute(
                    "INSERT INTO intel_entries (id, raw_item_id, topic, importance_score, stance, title_zh, summary_zh,"
                    " key_claims_json, catalysts_json, quotes_json, entities_text, model_name, prompt_version,"
                    " published_at_ms, extracted_at_ms) VALUES (?, ?, 'tech_ai', 8, 'NEUTRAL', 't', 's', '[]', '[]',"
                    " '[]', 'AI 腾讯AI', 'm', 'v', 1796550000000, 1796550000000)", (entry_id, entry_id))
            conn.execute(_ENTITY_SQL, (1, "TECH", "AI", "腾讯AI"))
            conn.execute(_ENTITY_SQL, (2, "TECH", "AI", "AI"))
            conn.execute(_ENTITY_SQL, (2, "TICKER", "brk.b", "Berkshire"))
            conn.execute(_ENTITY_SQL, (2, "TICKER", "BRK.B", "Berkshire B"))
        await db.close()
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("PRAGMA user_version = 0")

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    def _ids(self, path: Path) -> list[tuple[int, str]]:
        with closing(sqlite3.connect(path)) as conn:
            return conn.execute("SELECT intel_entry_id, canonical_id FROM item_entities ORDER BY 1, 2").fetchall()

    async def test_upgrade_repairs_ids_and_keeps_a_copy_of_the_old_file(self) -> None:
        db = IntelDatabase(self.path)
        await db.init()
        self.assertIsNotNone(await EntityRepo(db).get_entity_timeline("腾讯ai", days=36_500))
        async with db.read_conn() as conn:
            self.assertEqual(current_version(conn), LATEST_VERSION)
            hits = conn.execute("SELECT rowid FROM intel_fts WHERE intel_fts MATCH '\"腾讯AI\"'").fetchall()
        self.assertEqual([row[0] for row in hits], [1])
        await db.close()
        self.assertEqual(self._ids(self.path), [(1, "腾讯AI"), (2, "AI"), (2, "BRK.B")])
        copies = list_backups(self.path)
        self.assertEqual(len(copies), 1)
        self.assertIn((1, "AI"), self._ids(copies[0]))

        reopened = IntelDatabase(self.path)
        await reopened.init()
        await reopened.close()
        self.assertEqual(len(list_backups(self.path)), 1)

    async def test_failed_upgrade_leaves_the_database_untouched(self) -> None:
        before = self._ids(self.path)

        def _broken(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM item_entities")
            raise RuntimeError("boom")

        with patch("src.storage.db.migrations.MIGRATIONS", (_broken,)), self.assertRaises(RuntimeError):
            await IntelDatabase(self.path).init()
        self.assertEqual(self._ids(self.path), before)


class BackupTests(unittest.IsolatedAsyncioTestCase):
    async def test_backup_restore_round_trip_and_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "intel.db"
            db = IntelDatabase(path)
            await db.init()
            async with db.write_tx() as conn:
                conn.execute("INSERT INTO app_state VALUES ('k', 'old', 1)")
            first = await db.backup("2026-01-01")
            assert first is not None
            async with db.write_tx() as conn:
                conn.execute("UPDATE app_state SET value = 'new'")
            with self.assertRaisesRegex(BackupError, "in use"):
                restore_backup(path, first)
            await db.close()

            aside = restore_backup(path, first)
            assert aside is not None
            for file, expected in ((path, "old"), (aside, "new")):
                with closing(sqlite3.connect(file)) as conn:
                    self.assertEqual(conn.execute("SELECT value FROM app_state").fetchone()[0], expected)

            for offset in range(1, 50):
                create_daily_backup(path, str(date(2026, 1, 1) + timedelta(days=offset)))
            kept = sorted(p.stem for p in backup_dir_for(path).glob("daily-*.db"))
            self.assertEqual(kept[-7:], [f"daily-2026-02-{day:02d}" for day in range(13, 20)])
            self.assertLessEqual(len(kept), 11)
            self.assertEqual(kept[0], "daily-2026-01-25")

    async def test_damaged_backup_is_refused_and_nothing_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path, bad = Path(tmp) / "intel.db", Path(tmp) / "bad.db"
            path.write_bytes(b"current")
            bad.write_bytes(b"not a database" * 100)
            with self.assertRaises(BackupError):
                restore_backup(path, bad)
            self.assertEqual(path.read_bytes(), b"current")
