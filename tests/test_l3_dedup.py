"""Offline unit tests for L3 DedupService + L1 RawRepo persistence."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.common.schemas import CollectedItem, IngestItemRequest
from src.engine.dedup import DedupService
from src.storage.db.core import IntelDatabase
from src.storage.db.raw_repo import RawRepo


class TestDedupService(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db = IntelDatabase(Path(self._tmpdir.name) / "test_dedup.db")
        await self.db.init()
        self.raw_repo = RawRepo(self.db)
        self.dedup = DedupService(self.raw_repo)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmpdir.cleanup()

    async def test_canonical_url_and_youtube_dedup(self) -> None:
        item1 = CollectedItem(
            source_type="youtube",
            source_id="yt_semi",
            external_id="dQw4w9WgXcQ",
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ&si=tracking123",
            title="NVDA Blackwell Yield Deep Dive",
            author="SemiAnalysis",
            topic_hint="finance",
            published_at_ms=1_700_000_000_000,
            raw_text="A" * 160,
        )
        status1, id1, matched1 = await self.dedup.ingest_if_new(item1, ingested_at_ms=1_700_000_100_000)
        self.assertEqual((status1, matched1), ("created", None))

        item2 = IngestItemRequest(
            source_type="url",
            source_id="telegram_adhoc",
            url="https://youtu.be/dQw4w9WgXcQ?utm_source=telegram",
            text="Completely different summary text that is long enough to pass validation rules here.",
        )
        status2, id2, matched2 = await self.dedup.ingest_if_new(item2, ingested_at_ms=1_700_000_200_000)
        self.assertEqual((status2, id2, matched2), ("duplicate", id1, "canonical_url_hash"))

    async def test_external_id_dedup_with_null_url_no_null_collision(self) -> None:
        req1 = IngestItemRequest(
            source_type="android_wechat",
            source_id="wx_macro",
            external_id="wx_001",
            url=None,
            text="Macro briefing one: Federal Reserve dot plot remains higher for longer across Q1-Q3.",
        )
        req2 = IngestItemRequest(
            source_type="android_wechat",
            source_id="wx_macro",
            external_id="wx_002",
            url=None,
            text="Macro briefing two: Bank of England holds base rate steady while services CPI cools.",
        )
        s1, id1, _ = await self.dedup.ingest_if_new(req1, ingested_at_ms=1_700_000_000_000)
        s2, id2, _ = await self.dedup.ingest_if_new(req2, ingested_at_ms=1_700_000_001_000)
        self.assertEqual(s1, "created")
        self.assertEqual(s2, "created")
        self.assertNotEqual(id1, id2)

        replay = IngestItemRequest(
            source_type="android_wechat",
            source_id="wx_macro",
            external_id="wx_001",
            url=None,
            text="Slightly edited copy of macro briefing one with enough characters to validate cleanly.",
        )
        s3, id3, matched3 = await self.dedup.ingest_if_new(replay, ingested_at_ms=1_700_000_002_000)
        self.assertEqual((s3, id3, matched3), ("duplicate", id1, "external_id"))

    async def test_content_hash_ignores_mutable_header_and_skips_antibot_stubs(self) -> None:
        reddit_v1 = CollectedItem(
            source_type="reddit",
            source_id="r_localllama",
            external_id="abc111",
            url="https://www.reddit.com/r/LocalLLaMA/comments/abc111",
            title="Acme Model Benchmarks",
            published_at_ms=1_700_000_000_000,
            raw_text="[POST | r/LocalLLaMA | score=42 | comments=10]\nTitle: Acme Model\n"
            + "Long technical analysis about quantization throughput and KV cache efficiency in production. " * 2,
        )
        s1, id1, _ = await self.dedup.ingest_if_new(reddit_v1, ingested_at_ms=1_700_000_000_000)
        self.assertEqual(s1, "created")

        mirror_post = CollectedItem(
            source_type="rss",
            source_id="mirror_blog",
            external_id="mirror_1",
            url="https://mirror.example.org/post-1",
            title="Acme Model Benchmarks",
            published_at_ms=1_700_000_010_000,
            raw_text="[POST | mirror | score=999 | comments=200]\nTitle: Acme Model\n"
            + "  Long technical analysis about quantization throughput and KV cache efficiency in production.  " * 2,
        )
        s2, id2, matched2 = await self.dedup.ingest_if_new(mirror_post, ingested_at_ms=1_700_000_020_000)
        self.assertEqual((s2, id2, matched2), ("duplicate", id1, "content_hash"))

        stub_a = CollectedItem(
            source_type="url",
            source_id="adhoc",
            url="https://site-a.example.org/a",
            title="Stub A",
            published_at_ms=1_700_000_000_000,
            raw_text="Just a moment... Enable JavaScript and cookies to continue reading this article on our site.",
        )
        stub_b = CollectedItem(
            source_type="url",
            source_id="adhoc",
            url="https://site-b.example.org/b",
            title="Stub B",
            published_at_ms=1_700_000_000_000,
            raw_text="Just a moment... Enable JavaScript and cookies to continue reading this article on our site.",
        )
        sa, _, _ = await self.dedup.ingest_if_new(stub_a, ingested_at_ms=1_700_000_030_000)
        sb, _, _ = await self.dedup.ingest_if_new(stub_b, ingested_at_ms=1_700_000_040_000)
        self.assertEqual(sa, "created")
        self.assertEqual(sb, "created")

    async def test_estimated_timestamp_and_invalid_url_without_ext_id(self) -> None:
        req = IngestItemRequest(
            source_type="url",
            source_id="adhoc",
            url="https://example.org/no-pub-date",
            text="Valid article content explaining semiconductor packaging bottlenecks across CoWoS lines.",
        )
        status, row_id, _ = await self.dedup.ingest_if_new(req, ingested_at_ms=1_700_000_555_000)
        self.assertEqual(status, "created")
        pending = await self.raw_repo.fetch_pending_for_triage(limit=5)
        row = next(r for r in pending if r["id"] == row_id)
        self.assertEqual(row["published_at_ms"], 1_700_000_555_000)
        self.assertEqual(row["published_at_estimated"], 1)

        bad = IngestItemRequest(
            source_type="url",
            source_id="adhoc",
            url="ftp://example.org/not-http",
            text="Valid length text body exceeding fifty characters for schema validation.",
        )
        with self.assertRaises(ValueError):
            await self.dedup.ingest_if_new(bad)

    async def test_whitespace_text_and_blank_title_are_safe(self) -> None:
        blank = CollectedItem(
            source_type="rss",
            source_id="rss_blank",
            external_id="blank_1",
            title="Blank Body",
            published_at_ms=1_700_000_000_000,
            raw_text="   \n\t  ",
        )
        with self.assertRaises(ValueError):
            await self.dedup.ingest_if_new(blank)

        item = CollectedItem(
            source_type="rss",
            source_id="rss_blank",
            external_id="blank_2",
            title="   ",
            published_at_ms=1_700_000_000_000,
            raw_text="\n\n  \nReal body line\n" + ("More useful body text. " * 5),
        )
        status, raw_id, _ = await self.dedup.ingest_if_new(item, ingested_at_ms=1_700_000_100_000)
        self.assertEqual(status, "created")
        pending = await self.raw_repo.fetch_pending_for_triage(limit=10)
        row = next(r for r in pending if r["id"] == raw_id)
        self.assertEqual(row["title"], "Real body line")

    async def test_atomic_insert_path_used_when_repo_supports_it(self) -> None:
        class _AtomicRepo:
            def __init__(self) -> None:
                self.calls = 0

            async def find_duplicate(self, *args):
                raise AssertionError("legacy find_duplicate should not be used")

            async def insert_raw(self, **kwargs):
                raise AssertionError("legacy insert_raw should not be used")

            async def insert_raw_if_new(self, **kwargs):
                self.calls += 1
                return 7, self.calls > 1, "canonical_url_hash" if self.calls > 1 else None

        repo = _AtomicRepo()
        dedup = DedupService(repo)  # type: ignore[arg-type]
        item = CollectedItem(
            source_type="rss",
            source_id="atomic",
            external_id="a1",
            url="https://example.org/atomic",
            title="Atomic",
            published_at_ms=1_700_000_000_000,
            raw_text="Atomic insert body content for dedup service. " * 3,
        )
        self.assertEqual(await dedup.ingest_if_new(item), ("created", 7, None))
        self.assertEqual(await dedup.ingest_if_new(item), ("duplicate", 7, "canonical_url_hash"))

    async def test_legacy_repo_without_atomic_method_still_works(self) -> None:
        class _LegacyRepo:
            def __init__(self) -> None:
                self.rows: dict[int, dict] = {}

            async def find_duplicate(self, canonical_url_hash, source_id, external_id, content_hash):
                for row_id, row in self.rows.items():
                    if canonical_url_hash and row["canonical_url_hash"] == canonical_url_hash:
                        return row_id, "canonical_url_hash"
                return None

            async def insert_raw(self, **kwargs):
                row_id = len(self.rows) + 1
                self.rows[row_id] = kwargs
                return row_id

        repo = _LegacyRepo()
        dedup = DedupService(repo)  # type: ignore[arg-type]
        item = CollectedItem(
            source_type="rss",
            source_id="legacy",
            external_id="l1",
            url="https://example.org/legacy",
            title="Legacy",
            published_at_ms=1_700_000_000_000,
            raw_text="Legacy repo insert body content for dedup service. " * 3,
        )
        self.assertEqual(await dedup.ingest_if_new(item), ("created", 1, None))
        self.assertEqual(await dedup.ingest_if_new(item), ("duplicate", 1, "canonical_url_hash"))
