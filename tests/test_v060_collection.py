"""Regression tests for lossless, bounded and concurrent collection."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import httpx

from src.collectors.base import BaseCollector, FetchError, settle_published_ms
from src.collectors.feed_cache import FeedCache
from src.collectors.manager import CollectorManager
from src.collectors.rss import RssCollector
from src.collectors.text_decoding import decode_body
from src.common.schemas import CollectedItem
from src.config import SourceConfig
from src.storage.db.core import IntelDatabase
from src.storage.db.raw_repo import RawRepo
from src.storage.db.state_repo import StateRepo

NOW_MS = 1_796_550_000_000


def _item(source: SourceConfig, number: int) -> CollectedItem:
    return CollectedItem(
        source_type="rss", source_id=source.source_id, external_id=f"{source.source_id}-{number}",
        url=f"https://example.org/{source.source_id}/{number}", title=f"Item {number}",
        published_at_ms=NOW_MS, raw_text="Enough readable text for one collected item. " * 3)


def _source(source_id: str, host: str = "") -> SourceConfig:
    return SourceConfig(source_id=source_id, source_type="rss", url=f"https://{host or source_id}.example.org/rss")


class ScriptedCollector(BaseCollector):
    """Yields two items per source, then optionally hangs or fails."""

    def __init__(self, *, hang: set[str] | None = None) -> None:
        self.hang = hang or set()
        self.committed: list[str] = []
        self.active: list[str] = []
        self.peak = 0
        self.same_host_overlap = False

    async def iter_items(self, source: SourceConfig, *, now_ms: int) -> AsyncGenerator[CollectedItem]:
        host = str(source.url)
        self.same_host_overlap |= host in self.active
        self.active.append(host)
        self.peak = max(self.peak, len(self.active))
        try:
            if "silent" in self.hang and source.source_id == "silent":
                await asyncio.sleep(30)
            for number in (1, 2):
                await asyncio.sleep(0.002)
                yield _item(source, number)
            if source.source_id in self.hang:
                await asyncio.sleep(30)
        finally:
            self.active.remove(host)

    async def commit(self, source: SourceConfig) -> None:
        self.committed.append(source.source_id)


class ManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = IntelDatabase(Path(self._tmp.name) / "x.db")
        await self.db.init()
        self.repo = RawRepo(self.db)
        self.stored: list[str] = []
        self.reject: set[str] = set()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    async def _ingest(self, item: CollectedItem) -> tuple[str, int, str | None]:
        if item.external_id in self.reject:
            raise RuntimeError("database is locked")
        self.stored.append(str(item.external_id))
        return "created", len(self.stored), None

    def _manager(self, collector: Any, sources: list[SourceConfig], **kwargs: Any) -> CollectorManager:
        return CollectorManager(sources, self.repo, self._ingest, rss_collector=collector, **kwargs)

    async def test_one_failed_item_keeps_the_others_and_is_offered_again(self) -> None:
        collector = ScriptedCollector()
        self.reject = {"a-1"}
        manager = self._manager(collector, [_source("a")])
        totals = await manager.collect_all(now_ms=NOW_MS)
        self.assertEqual((totals["created"], totals["failed"]), (1, 0))
        self.assertEqual(collector.committed, [])
        self.reject = set()
        await manager.collect_all(now_ms=NOW_MS + 1)
        self.assertIn("a-1", self.stored)
        self.assertEqual(collector.committed, ["a"])
        await manager.close()

    async def test_time_limit_keeps_partial_results_and_fails_only_silent_sources(self) -> None:
        collector = ScriptedCollector(hang={"slow", "silent"})
        manager = self._manager(
            collector, [_source("slow"), _source("silent"), _source("ok")], source_timeout_sec=0.1)
        totals = await asyncio.wait_for(manager.collect_all(now_ms=NOW_MS), timeout=5)
        self.assertEqual((totals["created"], totals["failed"]), (4, 1))
        self.assertEqual(collector.committed, ["ok"])
        silent = await self.repo.get_health("silent")
        assert silent is not None
        self.assertEqual(silent.consecutive_failures, 1)
        await manager.close()

    async def test_hosts_run_in_parallel_but_never_twice_at_once(self) -> None:
        collector = ScriptedCollector()
        sources = [_source(f"s{i}", host=f"h{i % 4}") for i in range(12)]
        manager = self._manager(collector, sources)
        totals = await manager.collect_all(now_ms=NOW_MS)
        self.assertEqual(totals["created"], 24)
        self.assertEqual(collector.peak, 4)
        self.assertFalse(collector.same_host_overlap)
        await manager.close()


FEED = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry><id>1</id><title>T</title>
<link href="https://e.example.org/1"/><updated>2026-12-06T10:00:00Z</updated>
<summary>A summary that is comfortably longer than the fifty character minimum.</summary></entry></feed>"""


class ValidatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_validators_are_saved_only_after_commit_and_survive_a_restart(self) -> None:
        sent: list[str | None] = []

        def _handler(req: httpx.Request) -> httpx.Response:
            sent.append(req.headers.get("if-none-match"))
            if sent[-1] == '"v1"':
                return httpx.Response(304)
            return httpx.Response(200, headers={"ETag": '"v1"', "Content-Type": "application/xml"}, text=FEED)

        with tempfile.TemporaryDirectory() as tmp:
            db = IntelDatabase(Path(tmp) / "x.db")
            await db.init()
            source = _source("feed")

            def _collector() -> RssCollector:
                client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
                return RssCollector(client=client, feed_cache=FeedCache(StateRepo(db)))

            uncommitted = [item async for item in _collector().iter_items(source, now_ms=NOW_MS)]
            self.assertEqual(len(uncommitted), 1)
            self.assertEqual(len(await _collector().collect(source, now_ms=NOW_MS)), 1)
            self.assertEqual(await _collector().collect(source, now_ms=NOW_MS), [])
            self.assertEqual(sent, [None, None, '"v1"'])
            await db.close()


class DecodingTests(unittest.TestCase):
    CHINESE = "央行今日宣布下调存款准备金率，市场普遍预期流动性将进一步改善。" * 4

    def test_chinese_pages_decode_however_they_declare_themselves(self) -> None:
        gbk = self.CHINESE.encode("gbk")
        self.assertEqual(decode_body(gbk, "text/html; charset=gb2312"), self.CHINESE)
        self.assertIn(self.CHINESE, decode_body(b'<html><meta charset="gbk">' + gbk, "text/html"))
        self.assertEqual(decode_body(gbk, "text/html"), self.CHINESE)
        self.assertEqual(decode_body(gbk, "text/html; charset=iso-8859-1"), self.CHINESE)

    def test_utf8_wins_over_a_wrong_single_byte_declaration_and_latin_text_survives(self) -> None:
        self.assertEqual(decode_body(self.CHINESE.encode(), "text/html; charset=iso-8859-1"), self.CHINESE)
        french = "Le marché a été très animé près de l’Élysée, où l’été s’achève."
        self.assertEqual(decode_body(french.encode("cp1252"), "text/html"), french)

    def test_unreadable_text_is_rejected_instead_of_stored(self) -> None:
        with self.assertRaises(FetchError):
            decode_body(bytes(range(128, 256)) * 20, "text/html; charset=euc-jp")

    def test_future_publication_times_are_treated_as_estimates(self) -> None:
        self.assertEqual(settle_published_ms(NOW_MS + 3_600_000, NOW_MS), (NOW_MS, True))
        self.assertEqual(settle_published_ms(NOW_MS - 5, NOW_MS), (NOW_MS - 5, False))
