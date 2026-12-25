"""Offline unit tests for L1 SQLite WAL, FTS5 trigram+LIKE, 2-phase digest, pruning, and MarkdownArchive."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from src.common.schemas import IntelExtractionResult, NormalizedEntity
from src.common.time_utils import parse_datetime_to_ms
from src.storage.db.core import IntelDatabase
from src.storage.db.digest_repo import DigestRepo
from src.storage.db.entity_repo import EntityRepo
from src.storage.db._fts_query import _split_query_tokens
from src.storage.db.intel_repo import IntelRepo
from src.storage.db.raw_repo import RawRepo
from src.storage.db.schema import apply_schema, ensure_columns
from src.storage.markdown_archive import MarkdownArchive


class TestL1Storage(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = IntelDatabase(self.root / "intel_hub.db")
        await self.db.init()
        self.raw_repo = RawRepo(self.db)
        self.intel_repo = IntelRepo(self.db)
        self.entity_repo = EntityRepo(self.db)
        self.digest_repo = DigestRepo(self.db)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    async def test_init_idempotent_8_tables_and_ping(self) -> None:
        await self.db.init()
        self.assertTrue(await self.db.ping())
        self.assertGreater(await self.db.db_size_bytes(), 0)
        async with self.db.read_conn() as conn:
            names = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'intel_fts_%'"
                ).fetchall()
            }
        expected = {
            "raw_items",
            "intel_entries",
            "intel_fts",
            "item_entities",
            "digest_runs",
            "weekly_reviews",
            "source_health",
            "llm_usage_logs",
        }
        self.assertTrue(expected.issubset(names))
        for cut_table in ("ops_events", "runtime_settings", "scheduler_runs", "entity_aliases"):
            self.assertNotIn(cut_table, names)
        async with self.db.read_conn() as conn:
            idx = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name='uq_intel_raw_prompt'"
            ).fetchone()
        self.assertIsNotNone(idx)

    async def test_raw_dedup_null_urls_triage_and_retries(self) -> None:
        base_ms = 1_796_540_000_000
        id1 = await self.raw_repo.insert_raw(
            source_type="android_wechat",
            source_id="wx_macro",
            external_id="msg_001",
            url=None,
            canonical_url_hash=None,
            content_hash="ch_001",
            topic_hint="finance",
            title="WeChat Note 1",
            author="Macro",
            published_at_ms=base_ms,
            published_at_estimated=True,
            ingested_at_ms=base_ms,
            raw_text="Body one " * 20,
        )
        id2 = await self.raw_repo.insert_raw(
            source_type="android_wechat",
            source_id="wx_macro",
            external_id="msg_002",
            url=None,
            canonical_url_hash=None,
            content_hash="ch_002",
            topic_hint="finance",
            title="WeChat Note 2",
            author="Macro",
            published_at_ms=base_ms + 1000,
            published_at_estimated=False,
            ingested_at_ms=base_ms + 1000,
            raw_text="Body two " * 20,
        )
        self.assertNotEqual(id1, id2)
        self.assertEqual(
            await self.raw_repo.find_duplicate(None, "wx_macro", "msg_001", None),
            (id1, "external_id"),
        )
        self.assertEqual(
            await self.raw_repo.find_duplicate(None, "other", None, "ch_002"),
            (id2, "content_hash"),
        )

        pending = await self.raw_repo.fetch_pending_for_triage()
        self.assertEqual([r["id"] for r in pending], [id2, id1])  # newest first

        await self.raw_repo.mark_triaged(
            id1, keep=True, score=8, topic="finance", reason="Strong signal", triaged_at_ms=base_ms + 2000
        )
        await self.raw_repo.mark_triaged(
            id2, keep=False, score=3, topic="finance", reason="Noise", triaged_at_ms=base_ms + 2000
        )
        triaged = await self.raw_repo.fetch_triaged_for_extract()
        self.assertEqual([r["id"] for r in triaged], [id1])
        self.assertEqual(triaged[0]["triage_score"], 8)

        self.assertEqual(await self.raw_repo.record_prompt_failure(id1, "bad json", max_retries=2), "TRIAGED")
        self.assertEqual(await self.raw_repo.record_prompt_failure(id1, "bad json 2", max_retries=2), "FAILED")
        counts = await self.raw_repo.count_by_status()
        self.assertEqual(counts["FAILED"], 1)
        self.assertEqual(counts["REJECTED"], 1)

    async def test_triage_prompt_version_migration_and_round_trip(self) -> None:
        import sqlite3 as _sqlite3

        legacy_path = self.root / "legacy_triage.db"
        conn = _sqlite3.connect(legacy_path, isolation_level=None)
        conn.row_factory = _sqlite3.Row
        try:
            apply_schema(conn)
            conn.execute("ALTER TABLE raw_items DROP COLUMN triage_prompt_version")
            cols = {row[1] for row in conn.execute("PRAGMA table_info(raw_items)").fetchall()}
            self.assertNotIn("triage_prompt_version", cols)
            ensure_columns(conn)
            cols = {row[1] for row in conn.execute("PRAGMA table_info(raw_items)").fetchall()}
            self.assertIn("triage_prompt_version", cols)
        finally:
            conn.close()

        base_ms = 1_796_540_000_000
        raw_id = await self.raw_repo.insert_raw(
            source_type="rss",
            source_id="src_promptver",
            external_id="pv_1",
            url="https://example.com/pv1",
            canonical_url_hash="url_pv_1",
            content_hash="ch_pv_1",
            topic_hint="tech_ai",
            title="Prompt version row",
            published_at_ms=base_ms,
            ingested_at_ms=base_ms,
            raw_text="Prompt version body " * 10,
        )
        await self.raw_repo.mark_triaged(
            raw_id,
            keep=True,
            score=8,
            topic="tech_ai",
            reason="strong",
            triaged_at_ms=base_ms,
            prompt_version="v3",
        )
        async with self.db.read_conn() as conn:
            stored = conn.execute(
                "SELECT triage_prompt_version FROM raw_items WHERE id = ?", (raw_id,)
            ).fetchone()
        self.assertEqual(stored["triage_prompt_version"], "v3")

        legacy_id = await self.raw_repo.insert_raw(
            source_type="rss",
            source_id="src_promptver",
            external_id="pv_2",
            url="https://example.com/pv2",
            canonical_url_hash="url_pv_2",
            content_hash="ch_pv_2",
            topic_hint="headlines",
            title="No prompt version row",
            published_at_ms=base_ms + 1,
            ingested_at_ms=base_ms + 1,
            raw_text="Legacy triage body " * 10,
        )
        await self.raw_repo.mark_triaged(
            legacy_id, keep=False, score=2, topic="headlines", reason="noise", triaged_at_ms=base_ms
        )
        async with self.db.read_conn() as conn:
            legacy = conn.execute(
                "SELECT triage_prompt_version FROM raw_items WHERE id = ?", (legacy_id,)
            ).fetchone()
        self.assertIsNone(legacy["triage_prompt_version"])

    async def test_source_health_circuit_breaker_counters(self) -> None:
        t0 = 1_796_540_000_000
        h1 = await self.raw_repo.record_source_attempt(
            "yt_semi", "youtube", t0, success=False, error_msg="429", cooldown_until_ms=t0 + 3600_000
        )
        self.assertEqual(h1.consecutive_failures, 1)
        h2 = await self.raw_repo.record_source_attempt("yt_semi", "youtube", t0 + 1000, success=True, items_added=3)
        self.assertEqual(h2.consecutive_failures, 0)
        self.assertIsNone(h2.cooldown_until_ms)
        self.assertEqual(h2.items_ingested_total, 3)
        self.assertEqual(len(await self.raw_repo.list_health()), 1)

    async def test_fts5_trigram_and_short_cjk_like_and_punctuation(self) -> None:
        t0 = 1_796_540_000_000
        raw_id = await self.raw_repo.insert_raw(
            source_type="youtube",
            source_id="yt_semi",
            external_id="vid_1",
            url="https://youtube.com/watch?v=abcdefghijk",
            canonical_url_hash="urlhash_1",
            content_hash="ch_yt1",
            topic_hint="finance",
            title="Blackwell Yield & BARC.L",
            author="SemiAnalysis",
            published_at_ms=t0,
            ingested_at_ms=t0,
            raw_text="Nvidia Blackwell chip yield and C++ CUDA stack plus BARC.L allocation. " * 5,
        )
        extraction = IntelExtractionResult(
            topic="finance",
            importance_score=9,
            stance="BULLISH",
            title_zh="英伟达 Blackwell 芯片良率提升与 BARC.L 配置",
            summary_zh="美联储暂缓降息背景下，C++ 与 CUDA 生态巩固英伟达护城河。",
            key_claims=["芯片封装良率改善", "BARC.L 长期配置稳健"],
            entities=[],
            catalysts=["Q4出货加速"],
            quotes=[],
        )
        entities = [
            NormalizedEntity(
                entity_type="TICKER", canonical_id="NVDA", display_name="NVIDIA", sentiment="BULLISH", confidence=0.95
            ),
            NormalizedEntity(
                entity_type="TICKER", canonical_id="BARC.L", display_name="Barclays", sentiment="NEUTRAL", confidence=0.9
            ),
        ]
        entry_id = await self.intel_repo.insert_extraction(
            raw_item_id=raw_id,
            extraction=extraction,
            entities=entities,
            model_name="test-model",
            prompt_version="v1",
            published_at_ms=t0,
            extracted_at_ms=t0 + 5000,
        )
        self.assertGreater(entry_id, 0)

        for q in ("美联储", "芯片", "降息", "BARC.L", "C++", "NVDA 芯片", "NVDA芯片", "美联储，芯片"):
            total, items = await self.intel_repo.query_intel(q=q)
            self.assertEqual(total, 1, f"Failed query_intel for {q!r}")
            self.assertEqual(items[0]["id"], entry_id)

        ask_hits = await self.intel_repo.search_fts_or_like("英伟达最近的芯片动态是什么")
        self.assertEqual(len(ask_hits), 1)
        self.assertEqual(ask_hits[0]["id"], entry_id)

    async def test_2phase_digest_utc_quota_and_prune_maintenance(self) -> None:
        old_ms = parse_datetime_to_ms("2026-01-01T12:00:00Z")
        recent_ms = parse_datetime_to_ms("2026-12-06T12:00:00Z")
        assert old_ms is not None and recent_ms is not None

        old_extracted = await self.raw_repo.insert_raw(
            source_type="rss",
            source_id="rss1",
            external_id="old1",
            url="https://example.com/old1",
            canonical_url_hash="h_old1",
            content_hash="c_old1",
            title="Old Extracted",
            published_at_ms=old_ms,
            ingested_at_ms=old_ms,
            raw_text="Old extracted raw text " * 10,
        )
        old_pending = await self.raw_repo.insert_raw(
            source_type="rss",
            source_id="rss1",
            external_id="old_pending",
            url="https://example.com/oldp",
            canonical_url_hash="h_oldp",
            content_hash="c_oldp",
            title="Old Pending",
            published_at_ms=old_ms,
            ingested_at_ms=old_ms,
            raw_text="Keep pending raw text " * 10,
        )
        entry_id = await self.intel_repo.insert_extraction(
            raw_item_id=old_extracted,
            extraction=IntelExtractionResult(
                topic="tech_ai",
                importance_score=8,
                stance="INFO",
                title_zh="旧文章归档测试",
                summary_zh="验证 90 天裁剪不会删除 intel_entries 与 FTS。",
                key_claims=["长期保留结构化记忆"],
            ),
            entities=[],
            model_name="test-model",
            prompt_version="v1",
            published_at_ms=old_ms,
            extracted_at_ms=old_ms + 1000,
        )

        unassigned = await self.intel_repo.fetch_unassigned_for_digest(min_score=6)
        self.assertEqual(len(unassigned["tech_ai"]), 1)

        claimed = await self.digest_repo.commit_synthesized_digest(
            uk_date="2026-12-06",
            window_start_ms=old_ms,
            window_end_ms=recent_ms,
            entry_ids=[entry_id],
            digest_markdown="# Digest",
            archive_path="data/archives/daily/2026-12-06.md",
            created_at_ms=recent_ms,
        )
        self.assertEqual(claimed, 1)
        self.assertEqual((await self.digest_repo.get_digest("2026-12-06"))["status"], "SYNTHESIZED")
        await self.digest_repo.mark_digest_sent("2026-12-06", recent_ms + 500)
        self.assertEqual((await self.digest_repo.get_digest("2026-12-06"))["status"], "SENT")
        self.assertEqual(await self.intel_repo.fetch_unassigned_for_digest(min_score=6), {})

        await self.digest_repo.log_llm_usage(
            uk_date="2026-12-06",
            stage="extract",
            model_name="test-model",
            prompt_tokens=1000,
            cached_tokens=400,
            output_tokens=200,
            latency_ms=350,
            success=True,
            error_code=None,
            created_at_ms=recent_ms,
        )
        usage = await self.digest_repo.get_usage_since(recent_ms - 1000)
        self.assertEqual(usage["requests"], 1)
        self.assertEqual(usage["tokens"], 1200)  # prompt + output, no cached double count

        maint = await self.db.maintenance(retention_days=90, now_ms=recent_ms)
        self.assertEqual(maint["pruned_rows"], 1)
        async with self.db.read_conn() as conn:
            self.assertIsNone(
                conn.execute("SELECT raw_text FROM raw_items WHERE id = ?", (old_extracted,)).fetchone()["raw_text"]
            )
            self.assertIsNotNone(
                conn.execute("SELECT raw_text FROM raw_items WHERE id = ?", (old_pending,)).fetchone()["raw_text"]
            )
        total, _ = await self.intel_repo.query_intel(q="长期保留")
        self.assertEqual(total, 1)

    async def test_concurrent_writes_and_markdown_archive(self) -> None:
        t0 = 1_796_540_000_000
        tasks = [
            self.raw_repo.insert_raw(
                source_type="rss",
                source_id="batch",
                external_id=f"ext_{i}",
                url=f"https://example.com/{i}",
                canonical_url_hash=f"url_{i}",
                content_hash=f"ch_{i}",
                title=f"Title {i}",
                published_at_ms=t0 + i,
                ingested_at_ms=t0 + i,
                raw_text=f"Payload content {i} " * 10,
            )
            for i in range(15)
        ]
        ids = await asyncio.gather(*tasks)
        self.assertEqual(len(set(ids)), 15)

        archive = MarkdownArchive(self.root / "archives")
        daily_path = archive.write_daily("2026-12-06", "# Daily\nOK")
        weekly_path = archive.write_weekly("2026-W49", "# Weekly\nOK")
        self.assertEqual(daily_path.read_text(encoding="utf-8"), "# Daily\nOK")
        self.assertEqual(weekly_path.read_text(encoding="utf-8"), "# Weekly\nOK")
        with self.assertRaises(ValueError):
            archive.write_daily("../evil", "bad")

    async def test_maintenance_zero_retention_and_tavily_usage_isolation(self) -> None:
        old_ms = 1_780_000_000_000
        now_ms = 1_796_550_000_000
        rid = await self.raw_repo.insert_raw(
            source_type="rss",
            source_id="src_keep",
            external_id="keep_1",
            url="https://example.com/keep",
            canonical_url_hash="url_keep",
            content_hash="ch_keep",
            title="Keep Forever",
            published_at_ms=old_ms,
            ingested_at_ms=old_ms,
            raw_text="Should survive retention_days=0 " * 5,
        )
        await self.raw_repo.mark_triaged(rid, keep=True, score=8, topic="tech_ai", reason="good", triaged_at_ms=old_ms)
        await self.intel_repo.insert_extraction(
            raw_item_id=rid,
            extraction=IntelExtractionResult(
                topic="tech_ai",
                importance_score=8,
                stance="INFO",
                title_zh="保留正文测试",
                summary_zh="正文不应在 retention_days=0 时被删除",
            ),
            entities=[],
            model_name="test-model",
            prompt_version="v1",
            published_at_ms=old_ms,
            extracted_at_ms=old_ms,
        )

        maint_zero = await self.db.maintenance(retention_days=0, now_ms=now_ms)
        self.assertEqual(maint_zero["pruned_rows"], 0)
        async with self.db.read_conn() as conn:
            self.assertIsNotNone(
                conn.execute("SELECT raw_text FROM raw_items WHERE id = ?", (rid,)).fetchone()["raw_text"]
            )

        await self.digest_repo.log_llm_usage(
            uk_date="2026-12-06",
            stage="tavily_search",
            model_name="tavily-key-1",
            prompt_tokens=0,
            cached_tokens=0,
            output_tokens=0,
            latency_ms=120,
            success=True,
            error_code=None,
            created_at_ms=now_ms,
        )
        await self.digest_repo.log_llm_usage(
            uk_date="2026-12-06",
            stage="extract",
            model_name="test-model",
            prompt_tokens=300,
            cached_tokens=0,
            output_tokens=100,
            latency_ms=200,
            success=True,
            error_code=None,
            created_at_ms=now_ms,
        )
        llm_usage = await self.digest_repo.get_usage_since(now_ms - 1000)
        self.assertEqual(llm_usage["requests"], 1)
        self.assertEqual(llm_usage["tokens"], 400)
        tavily_counts = await self.digest_repo.get_stage_counts_by_model("tavily_search", now_ms - 1000)
        self.assertEqual(tavily_counts, {"tavily-key-1": 1})

    async def test_digest_selection_limits_per_topic_not_globally(self) -> None:
        base_ms = 1_796_540_000_000
        for idx in range(3):
            rid = await self.raw_repo.insert_raw(
                source_type="rss",
                source_id="src_topic",
                external_id=f"topic_{idx}",
                url=f"https://example.com/topic/{idx}",
                canonical_url_hash=f"url_topic_{idx}",
                content_hash=f"ch_topic_{idx}",
                title=f"Topic {idx}",
                published_at_ms=base_ms + idx,
                ingested_at_ms=base_ms + idx,
                raw_text="body " * 20,
            )
            await self.raw_repo.mark_triaged(
                rid, keep=True, score=8, topic="tech_ai", reason="good", triaged_at_ms=base_ms + idx
            )
            await self.intel_repo.insert_extraction(
                raw_item_id=rid,
                extraction=IntelExtractionResult(
                    topic="tech_ai",
                    importance_score=8 - idx,
                    stance="INFO",
                    title_zh=f"条目 {idx}",
                    summary_zh="摘要",
                ),
                entities=[],
                model_name="test-model",
                prompt_version="v1",
                published_at_ms=base_ms + idx,
                extracted_at_ms=base_ms + idx,
            )
        grouped = await self.intel_repo.fetch_unassigned_for_digest(min_score=6, limit_per_topic=2)
        self.assertEqual(len(grouped["tech_ai"]), 2)
        self.assertEqual({int(row["id"]) for row in grouped["tech_ai"]}, {1, 2})

    async def test_digest_pool_excludes_signal_only_sources(self) -> None:
        base_ms = 1_796_540_000_000
        for idx, source_id in enumerate(("src_news", "src_blog")):
            rid = await self.raw_repo.insert_raw(
                source_type="rss",
                source_id=source_id,
                external_id=f"excl_{idx}",
                url=f"https://example.com/excl/{idx}",
                canonical_url_hash=f"url_excl_{idx}",
                content_hash=f"ch_excl_{idx}",
                title=f"Excl {idx}",
                published_at_ms=base_ms + idx,
                ingested_at_ms=base_ms + idx,
                raw_text="body " * 20,
            )
            await self.raw_repo.mark_triaged(
                rid, keep=True, score=8, topic="tech_ai", reason="good", triaged_at_ms=base_ms + idx
            )
            await self.intel_repo.insert_extraction(
                raw_item_id=rid,
                extraction=IntelExtractionResult(
                    topic="tech_ai",
                    importance_score=9 - idx,
                    stance="INFO",
                    title_zh=f"条目 {idx}",
                    summary_zh="摘要",
                ),
                entities=[],
                model_name="test-model",
                prompt_version="v1",
                published_at_ms=base_ms + idx,
                extracted_at_ms=base_ms + idx,
            )
        grouped = await self.intel_repo.fetch_unassigned_for_digest(
            min_score=6, limit_per_topic=5, exclude_source_ids=("src_blog",)
        )
        self.assertEqual([row["source_id"] for row in grouped["tech_ai"]], ["src_news"])
        kept = await self.intel_repo.fetch_unassigned_for_digest(min_score=6, limit_per_topic=5)
        self.assertEqual(len(kept["tech_ai"]), 2)
        morning = await self.intel_repo.fetch_recent_by_topic(
            since_ms=base_ms, min_score=6, limit_per_topic=5, exclude_source_ids=("src_blog",)
        )
        self.assertEqual([row["source_id"] for row in morning["tech_ai"]], ["src_news"])
        morning_all = await self.intel_repo.fetch_recent_by_topic(
            since_ms=base_ms, min_score=6, limit_per_topic=5
        )
        self.assertEqual(len(morning_all["tech_ai"]), 2)

    async def test_insert_raw_if_new_atomic_dedup(self) -> None:
        base_ms = 1_796_540_000_000
        kwargs = {
            "source_type": "rss",
            "source_id": "src_atomic",
            "external_id": "ext_atomic_1",
            "url": "https://example.com/atomic/1?utm_source=x",
            "canonical_url_hash": "url_atomic_1",
            "content_hash": "ch_atomic_1",
            "title": "Atomic Insert",
            "published_at_ms": base_ms,
            "ingested_at_ms": base_ms,
            "raw_text": "Atomic dedup body " * 10,
        }
        first_id, first_dup, first_match = await self.raw_repo.insert_raw_if_new(**kwargs)
        self.assertFalse(first_dup)
        self.assertIsNone(first_match)

        second_id, second_dup, second_match = await self.raw_repo.insert_raw_if_new(**kwargs)
        self.assertTrue(second_dup)
        self.assertEqual(second_id, first_id)
        self.assertEqual(second_match, "canonical_url_hash")

        counts = await self.raw_repo.count_by_status()
        self.assertEqual(counts["PENDING"], 1)

    async def test_insert_extraction_idempotent_per_prompt_version(self) -> None:
        base_ms = 1_796_540_000_000
        raw_id = await self.raw_repo.insert_raw(
            source_type="rss",
            source_id="src_extract",
            external_id="ext_idem_1",
            url="https://example.com/idem/1",
            canonical_url_hash="url_idem_1",
            content_hash="ch_idem_1",
            title="Idempotent Extraction",
            published_at_ms=base_ms,
            ingested_at_ms=base_ms,
            raw_text="Idempotent extraction body " * 10,
        )
        extraction = IntelExtractionResult(
            topic="tech_ai",
            importance_score=8,
            stance="INFO",
            title_zh="幂等抽取",
            summary_zh="同一 prompt_version 不应重复写入。",
        )
        first = await self.intel_repo.insert_extraction(
            raw_item_id=raw_id,
            extraction=extraction,
            entities=[NormalizedEntity(entity_type="TICKER", canonical_id="NVDA", display_name="NVIDIA")],
            model_name="test-model",
            prompt_version="v1",
            published_at_ms=base_ms,
            extracted_at_ms=base_ms,
        )
        retry = await self.intel_repo.insert_extraction(
            raw_item_id=raw_id,
            extraction=extraction.model_copy(update={"title_zh": "重复抽取"}),
            entities=[],
            model_name="test-model",
            prompt_version="v1",
            published_at_ms=base_ms,
            extracted_at_ms=base_ms + 1,
        )
        self.assertEqual(first, retry)
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                "SELECT COUNT(*) AS c FROM intel_entries WHERE raw_item_id = ? AND prompt_version = 'v1'",
                (raw_id,),
            ).fetchone()
            status = conn.execute("SELECT status FROM raw_items WHERE id = ?", (raw_id,)).fetchone()
        self.assertEqual(rows["c"], 1)
        self.assertEqual(status["status"], "EXTRACTED")

        v2 = await self.intel_repo.insert_extraction(
            raw_item_id=raw_id,
            extraction=extraction,
            entities=[],
            model_name="test-model",
            prompt_version="v2",
            published_at_ms=base_ms,
            extracted_at_ms=base_ms + 2,
        )
        self.assertNotEqual(first, v2)

    async def test_digest_commit_guards_sent_and_partial_rows(self) -> None:
        base_ms = 1_796_540_000_000
        raw_id = await self.raw_repo.insert_raw(
            source_type="rss",
            source_id="src_digest_guard",
            external_id="ext_digest_guard",
            url="https://example.com/digest-guard",
            canonical_url_hash="url_digest_guard",
            content_hash="ch_digest_guard",
            title="Digest Guard",
            published_at_ms=base_ms,
            ingested_at_ms=base_ms,
            raw_text="Digest guard body " * 10,
        )
        entry_id = await self.intel_repo.insert_extraction(
            raw_item_id=raw_id,
            extraction=IntelExtractionResult(
                topic="finance",
                importance_score=8,
                stance="INFO",
                title_zh="摘要保护",
                summary_zh="已发送摘要不应被覆盖。",
            ),
            entities=[],
            model_name="test-model",
            prompt_version="v1",
            published_at_ms=base_ms,
            extracted_at_ms=base_ms,
        )
        commit_kwargs = {
            "uk_date": "2026-12-07",
            "window_start_ms": base_ms,
            "window_end_ms": base_ms + 1000,
            "entry_ids": [entry_id],
            "digest_markdown": "# Original Digest",
            "archive_path": "data/archives/daily/2026-12-07.md",
            "created_at_ms": base_ms,
        }
        self.assertEqual(await self.digest_repo.commit_synthesized_digest(**commit_kwargs), 1)
        await self.digest_repo.mark_digest_sent("2026-12-07", base_ms + 500, sent_chunks=2)
        self.assertEqual(
            await self.digest_repo.commit_synthesized_digest(
                **{**commit_kwargs, "digest_markdown": "# Overwritten", "entry_ids": [entry_id]}
            ),
            0,
        )
        stored = await self.digest_repo.get_digest("2026-12-07")
        self.assertEqual(stored["digest_markdown"], "# Original Digest")
        self.assertEqual(stored["status"], "SENT")

        partial_date = "2026-12-08"
        partial_kwargs = {**commit_kwargs, "uk_date": partial_date, "entry_ids": []}
        await self.digest_repo.commit_synthesized_digest(**partial_kwargs)
        await self.digest_repo.update_digest_progress(partial_date, 1)
        self.assertEqual(
            await self.digest_repo.commit_synthesized_digest(
                **{**partial_kwargs, "digest_markdown": "# Partial Overwrite"}
            ),
            0,
        )
        partial = await self.digest_repo.get_digest(partial_date)
        self.assertEqual(partial["digest_markdown"], "# Original Digest")
        self.assertEqual(partial["sent_chunks"], 1)

    def test_mixed_cjk_ascii_tokenizer_boundaries(self) -> None:
        fts, short = _split_query_tokens("NVDA财报")
        self.assertEqual(fts, ["NVDA"])
        self.assertEqual(short, ["财报"])

        fts, short = _split_query_tokens("NVIDIA开源模型", expand_cjk_phrases=True)
        self.assertEqual(fts, ["NVIDIA", "开源模", "源模型"])
        self.assertEqual(short, [])

        fts, short = _split_query_tokens("美联储，芯片")
        self.assertEqual(fts, ["美联储"])
        self.assertEqual(short, ["芯片"])

    async def test_legacy_duplicate_rows_skip_unique_index_without_crash(self) -> None:
        import sqlite3 as _sqlite3

        legacy_path = self.root / "legacy.db"
        conn = _sqlite3.connect(legacy_path, isolation_level=None)
        conn.row_factory = _sqlite3.Row
        try:
            apply_schema(conn)
            conn.execute("DROP INDEX IF EXISTS uq_intel_raw_prompt")
            conn.execute(
                "INSERT INTO raw_items (source_type, source_id, title, published_at_ms, ingested_at_ms, char_count)"
                " VALUES ('rss', 'legacy', 'Legacy', 1, 1, 10)"
            )
            for _ in range(2):
                conn.execute(
                    "INSERT INTO intel_entries ("
                    "raw_item_id, topic, importance_score, stance, title_zh, summary_zh,"
                    "model_name, prompt_version, published_at_ms, extracted_at_ms"
                    ") VALUES (1, 'finance', 8, 'INFO', '旧数据', '重复行', 'm', 'v1', 1, 1)"
                )
            with self.assertLogs("src.storage.db.schema", level="WARNING"):
                apply_schema(conn)
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name='uq_intel_raw_prompt'"
            ).fetchone()
            self.assertIsNone(row)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
