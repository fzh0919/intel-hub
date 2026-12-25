"""Offline v0.3.0 tests: DB migration, Telegram document, resumable delivery, commands."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx

from src.bot.commands import BotCommands
from src.bot.telegram_client import TelegramClient
from src.config import PipelineConfig
from src.storage.db.core import IntelDatabase
from src.storage.db.digest_repo import DigestRepo
from src.storage.db.schema import apply_schema, ensure_columns
from src.storage.db.story_repo import StoryRepo
from tests.helpers import make_commands

_NEW_COLUMNS = (
    ("digest_runs", "html_archive_path"),
    ("digest_runs", "telegram_doc_sent"),
    ("digest_stories", "visual_blocks_json"),
)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


class TestLegacyMigrations(unittest.IsolatedAsyncioTestCase):
    async def test_idempotent_legacy_migration_and_visual_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            db = IntelDatabase(db_path)
            await db.init()
            await db.close()

            # Simulate a pre-v0.3.0 DB by removing the three new columns.
            conn = sqlite3.connect(db_path)
            try:
                for table, column in _NEW_COLUMNS:
                    conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
                conn.commit()
                for table, column in _NEW_COLUMNS:
                    self.assertNotIn(column, _columns(conn, table))
                for _ in range(2):  # repeated startup migrations stay idempotent
                    apply_schema(conn)
                    ensure_columns(conn)
                    ensure_columns(conn)
                conn.commit()
                for table, column in _NEW_COLUMNS:
                    self.assertIn(column, _columns(conn, table))
            finally:
                conn.close()

            db = IntelDatabase(db_path)
            await db.init()
            try:
                repo = StoryRepo(db)
                blocks = {"deck": "导语", "key_figures": [{"num": "3.2", "label": "增幅"}],
                          "timeline": None}
                await repo.replace_run_stories(
                    "2026-12-07-pm", "2026-12-07", "evening",
                    [{"story_code": "E1", "topic": "finance", "headline": "标题",
                      "visual_blocks": blocks, "entry_ids": [1]}], created_at_ms=1)
                rows = await repo.list_stories_for_run("2026-12-07-pm")
                self.assertEqual(rows[0]["visual_blocks"], blocks)
            finally:
                await db.close()


class TestTelegramDocument(unittest.IsolatedAsyncioTestCase):
    async def test_multipart_upload_and_html_caption_fallback(self) -> None:
        seen: list[bytes] = []
        caption_modes: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if not request.url.path.endswith("/sendDocument"):
                return httpx.Response(200, json={"ok": True})
            seen.append(request.content)
            has_parse_mode = b'name="parse_mode"' in request.content
            caption_modes.append(b'name="caption"' in request.content and has_parse_mode and b"HTML")
            if has_parse_mode:
                return httpx.Response(400, json={"ok": False, "description": "bad entities"})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})

        tg = TelegramClient("123456:SECRET_TOKEN_VALUE", transport=httpx.MockTransport(handler))
        try:
            with self.assertLogs("src.bot.telegram_client", level="WARNING") as logs:
                ok = await tg.send_document(
                    42, "intel-hub-2026-12-07.html", b"<html>x</html>",
                    caption="<b>晚报</b> <bad>")
            self.assertTrue(ok)
            self.assertEqual(len(seen), 2)
            self.assertIn(b'name="document"', seen[0])
            self.assertIn(b"intel-hub-2026-12-07.html", seen[0])
            self.assertIn(b"text/html", seen[0])
            self.assertEqual(sum(1 for flag in caption_modes if flag), 1)
            self.assertIn(b"name=\"caption\"", seen[1])
            self.assertNotIn(b'name="parse_mode"', seen[1])
            self.assertFalse(any("SECRET_TOKEN_VALUE" in line for line in logs.output))
        finally:
            await tg.close()


class TestResumableDelivery(unittest.IsolatedAsyncioTestCase):
    async def test_chunks_ok_doc_fail_then_document_only_retry(self) -> None:
        state = {"doc_fail": True, "messages": 0, "documents": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/sendDocument"):
                state["documents"] += 1
                if state["doc_fail"]:
                    return httpx.Response(500, json={"ok": False})
                return httpx.Response(200, json={"ok": True})
            state["messages"] += 1
            return httpx.Response(200, json={"ok": True})

        with tempfile.TemporaryDirectory() as tmp:
            db = IntelDatabase(Path(tmp) / "intel.db")
            await db.init()
            repo = DigestRepo(db)
            html_path = Path(tmp) / "2026-12-07-pm.html"
            html_path.write_text("<!DOCTYPE html><p>晚报</p>", encoding="utf-8")
            chunks = ["<b>第一条</b>", "<b>第二条</b>"]
            await repo.commit_synthesized_digest(
                uk_date="2026-12-07-pm", window_start_ms=1, window_end_ms=2,
                entry_ids=[], digest_markdown="# 晚报", archive_path=str(Path(tmp) / "x.md"),
                telegram_chunks=chunks, html_archive_path=str(html_path), created_at_ms=1)

            tg = TelegramClient("123:TOKEN", transport=httpx.MockTransport(handler))
            try:
                async def progress(count: int) -> None:
                    await repo.update_digest_progress("2026-12-07-pm", count)

                async def doc_sent() -> None:
                    await repo.mark_digest_doc_sent("2026-12-07-pm")

                ok = await tg.deliver_digest(
                    7, chunks=chunks, start_at=0, on_chunk_sent=progress,
                    html_path=str(html_path), doc_filename="intel-hub-2026-12-07.html",
                    doc_caption="Intel Hub · 2026-12-07-pm", on_doc_sent=doc_sent)
                self.assertFalse(ok)
                saved = await repo.get_digest("2026-12-07-pm")
                assert saved is not None
                self.assertEqual(saved["status"], "SYNTHESIZED")
                self.assertEqual(saved["sent_chunks"], 2)
                self.assertEqual(saved["telegram_doc_sent"], 0)

                # Retry: no message is re-sent, only the document is retried.
                state.update({"doc_fail": False, "messages": 0, "documents": 0})
                ok = await tg.deliver_digest(
                    7, chunks=chunks, start_at=int(saved["sent_chunks"]),
                    html_path=str(html_path), on_doc_sent=doc_sent)
                self.assertTrue(ok)
                self.assertEqual(state["messages"], 0)
                self.assertEqual(state["documents"], 1)
                await repo.mark_digest_sent("2026-12-07-pm", 99, len(chunks), doc_sent=True)
                done = await repo.get_digest("2026-12-07-pm")
                assert done is not None
                self.assertEqual(done["status"], "SENT")
                self.assertEqual(done["telegram_doc_sent"], 1)
            finally:
                await tg.close()
                await db.close()


class _FakeQueryService:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    async def get_latest_digest(self, uk_date: str | None = None) -> dict[str, Any] | None:
        if uk_date is not None:
            return next((r for r in self._rows if r["uk_date"] == uk_date), None)
        return self._rows[0] if self._rows else None

    async def list_issue_stories(self, run_key: str) -> list[dict[str, Any]]:
        _ = run_key
        return []


class _FakeDigestRepo:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.unsent: dict[str, Any] | None = None

    async def list_recent_digests(self, since_uk_date: str, limit: int = 30) -> list[dict[str, Any]]:
        _ = (since_uk_date, limit)
        return list(self._rows)

    async def get_digest(self, uk_date: str | None = None) -> dict[str, Any] | None:
        return next((row for row in self._rows if row["uk_date"] == uk_date), None)

    async def get_latest_unsent_digest(self, edition_suffix: str | None = None) -> dict[str, Any] | None:
        _ = edition_suffix
        return self.unsent


class TestDigestCommands(unittest.IsolatedAsyncioTestCase):
    def _commands(self, rows: list[dict[str, Any]], **kwargs: Any) -> BotCommands:
        return make_commands(
            collector_manager=None, query_service=_FakeQueryService(rows),
            raw_repo=None, intel_repo=None, digest_repo=_FakeDigestRepo(rows),
            rate_limiter=None, llm_client=None, markdown_archive=None, db=None, **kwargs)

    async def test_saved_html_reattached_and_text_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            am_path = Path(tmp) / "2026-12-08-am.html"
            pm_path = Path(tmp) / "2026-12-07-pm.html"
            am_path.write_text("<html>am</html>", encoding="utf-8")
            pm_path.write_text("<html>pm</html>", encoding="utf-8")
            pm_row = {"uk_date": "2026-12-07-pm", "status": "SENT",
                      "html_archive_path": str(pm_path), "telegram_doc_sent": 0,
                      "digest_markdown": "# 晚报\n\n## 金融 (`finance`)\n利率内容"}
            am_row = {"uk_date": "2026-12-08-am", "status": "SENT",
                      "html_archive_path": str(am_path), "telegram_doc_sent": 1,
                      "digest_markdown": "# 晨报\n\n## 头条 (`headlines`)\n隔夜要闻"}
            rows = [pm_row, am_row]
            cmds = self._commands(rows)
            plan = await cmds.dispatch_plan("/digest am")
            self.assertEqual(plan.html_path, str(am_path))
            self.assertEqual(plan.doc_filename, "intel-hub-2026-12-08-am.html")

            plan = await cmds.dispatch_plan("/digest pm")
            self.assertEqual(plan.html_path, str(pm_path))

            plan = await cmds.dispatch_plan("/digest text")
            self.assertIsNone(plan.html_path)
            self.assertIn("## 金融 (`finance`)", "\n".join(plan.chunks))
            plan = await cmds.dispatch_plan("/digest text am")
            self.assertIsNone(plan.html_path)
            self.assertIn("## 头条 (`headlines`)", "\n".join(plan.chunks))

    async def test_html_disabled_keeps_v023_full_text_chunks(self) -> None:
        tg = AsyncMock()
        cmds = self._commands(
            [], pipeline_config=PipelineConfig(html_briefing_enabled=False), telegram_client=tg)
        result = {"status": "synthesized", "uk_date": "2026-12-08-am",
                  "telegram_chunks": ["<b>v0.2.3 全文晨报</b>"], "sent_chunks": 0}
        with (
            patch("src.briefing_service.run_morning_brief", new=AsyncMock(return_value=result)) as run,
            patch("src.briefing_service.BriefingService.is_due", return_value=False),  # whatever the time of day
        ):
            await cmds.dispatch_plan("/digest run am")
        sent = tg.deliver_digest.await_args.kwargs
        self.assertIsNone(sent["html_path"])
        self.assertIn("<b>v0.2.3 全文晨报</b>", sent["chunks"])
        self.assertFalse(run.await_args.kwargs["options"].enabled)

    async def test_digest_am_resends_document_via_bot_handler(self) -> None:
        from src.bot.handlers import BotHandler
        from src.bot.telegram_client import TelegramClient
        with tempfile.TemporaryDirectory() as tmp:
            am_path = Path(tmp) / "2026-12-08-am.html"
            am_path.write_text("<html>am</html>", encoding="utf-8")
            rows = [{"uk_date": "2026-12-08-am", "status": "SENT",
                     "html_archive_path": str(am_path), "telegram_doc_sent": 1,
                     "digest_markdown": "# 晨报"}]
            cmds = self._commands(rows)
            seen: list[str] = []

            def handler(req: httpx.Request) -> httpx.Response:
                seen.append(req.url.path)
                return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

            tg = TelegramClient("tok", transport=httpx.MockTransport(handler))
            bot = BotHandler(telegram_client=tg, commands=cmds, allowed_chat_id=42)
            await bot.handle_update({"update_id": 1, "message": {"chat": {"id": 42}, "from": {"id": 42}, "text": "/digest am"}})
            await tg.close()
            self.assertTrue(any(p.endswith("/sendDocument") for p in seen))

    async def test_count_ingested_since_and_funnel_stats_window(self) -> None:
        from src.pipeline.briefing_html import build_funnel_stats
        from src.storage.db.core import IntelDatabase
        from src.storage.db.raw_repo import RawRepo
        with tempfile.TemporaryDirectory() as tmp:
            db = IntelDatabase(Path(tmp) / "t.db")
            await db.init()
            try:
                repo = RawRepo(db)
                async with db.write_tx() as conn:
                    conn.execute(
                        "INSERT INTO raw_items (source_id, source_type, url, canonical_url_hash, content_hash, "
                        "title, raw_text, char_count, published_at_ms, ingested_at_ms, status) VALUES "
                        "('s1','rss','https://a.test/1','h1','c1','t1','b1',2,1000,1000,'EXTRACTED'),"
                        "('s1','rss','https://a.test/2','h2','c2','t2','b2',2,5000,5000,'EXTRACTED')"
                    )
                self.assertEqual(await repo.count_ingested_since(3000), 1)
                stats = await build_funnel_stats(repo, window_hours=24, selected_count=1, since_ms=3000)
                self.assertEqual(stats.get("raw_count"), 1)
            finally:
                await db.close()


if __name__ == "__main__":
    unittest.main()
