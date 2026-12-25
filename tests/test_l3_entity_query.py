"""Offline unit tests for L3 EntityNormalizer and QueryService."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.common.schemas import EntityExtraction, IntelExtractionResult
from src.config import AliasEntry
from src.engine.entity_normalizer import EntityNormalizer
from src.engine.query_service import QueryService
from src.storage.db.core import IntelDatabase
from src.storage.db.digest_repo import DigestRepo
from src.storage.db.entity_repo import EntityRepo
from src.storage.db.intel_repo import IntelRepo
from src.storage.db.raw_repo import RawRepo


class TestEntityNormalizer(unittest.TestCase):
    def setUp(self) -> None:
        aliases = {
            "nvidia": AliasEntry(entity_type="TICKER", canonical_id="NVDA", display_name="NVIDIA"),
            "英伟达": AliasEntry(entity_type="TICKER", canonical_id="NVDA", display_name="NVIDIA"),
            "microsoft": AliasEntry(entity_type="TICKER", canonical_id="MSFT", display_name="Microsoft"),
            "apple": AliasEntry(entity_type="TICKER", canonical_id="AAPL", display_name="Apple"),
            "arm": AliasEntry(entity_type="TICKER", canonical_id="ARM", display_name="Arm Holdings"),
        }
        self.normalizer = EntityNormalizer(aliases)

    def test_aliases_yahoo_tickers_and_dedup(self) -> None:
        candidates = [
            EntityExtraction(entity_type="COMPANY", name="英伟达", sentiment="BULLISH", confidence=0.9),
            EntityExtraction(entity_type="TICKER", name="$NVDA", sentiment="NEUTRAL", confidence=0.7),
            EntityExtraction(entity_type="TICKER", name="LON:BARC", sentiment="INFO", confidence=0.8),
            EntityExtraction(entity_type="COMPANY", name="microsoft", sentiment="BULLISH", confidence=0.85),
        ]
        normalized = self.normalizer.normalize(candidates, topic="finance")
        by_id = {e.canonical_id: e for e in normalized}
        self.assertEqual(set(by_id), {"NVDA", "BARC.L", "MSFT"})
        self.assertEqual(by_id["NVDA"].sentiment, "BULLISH")
        self.assertEqual(by_id["NVDA"].confidence, 0.9)
        text = self.normalizer.format_entities_text(normalized)
        self.assertIn("NVDA NVIDIA", text)
        self.assertIn("MSFT", text)

    def test_ambiguity_guard_prevents_false_ticker_promotion(self) -> None:
        tech_arm = self.normalizer.normalize(
            [EntityExtraction(entity_type="TECH", name="ARM", sentiment="INFO", confidence=0.9)],
            topic="tech_ai",
        )
        self.assertEqual(tech_arm[0].entity_type, "TECH")

        uk_apple = self.normalizer.normalize(
            [EntityExtraction(entity_type="COMPANY", name="Apple", sentiment="INFO", confidence=0.8)],
            topic="politics",
        )
        self.assertEqual(uk_apple[0].entity_type, "COMPANY")

        fin_apple = self.normalizer.normalize(
            [EntityExtraction(entity_type="COMPANY", name="Apple", sentiment="BULLISH", confidence=0.8)],
            topic="finance",
        )
        self.assertEqual(fin_apple[0].entity_type, "TICKER")
        self.assertEqual(fin_apple[0].canonical_id, "AAPL")


class TestQueryService(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = IntelDatabase(Path(self._tmp.name) / "query_test.db")
        await self.db.init()
        self.raw_repo = RawRepo(self.db)
        self.intel_repo = IntelRepo(self.db)
        self.entity_repo = EntityRepo(self.db)
        self.digest_repo = DigestRepo(self.db)
        aliases = {
            "nvidia": AliasEntry(entity_type="TICKER", canonical_id="NVDA", display_name="NVIDIA"),
        }
        self.normalizer = EntityNormalizer(aliases)
        self.query_service = QueryService(
            self.intel_repo, self.entity_repo, self.digest_repo, alias_lookup=aliases
        )

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    async def test_timeline_and_ask_reranking(self) -> None:
        now_ms = 1_796_540_000_000
        old_ms = now_ms - 25 * 86_400_000
        recent_ms = now_ms - 1 * 86_400_000

        r_old = await self.raw_repo.insert_raw(
            source_type="rss",
            source_id="rss1",
            external_id="e1",
            url="https://example.com/1",
            canonical_url_hash="u1",
            content_hash="c1",
            title="Old Nvidia piece",
            published_at_ms=old_ms,
            ingested_at_ms=old_ms,
            raw_text="Nvidia GPU demand note " * 10,
        )
        r_new = await self.raw_repo.insert_raw(
            source_type="youtube",
            source_id="yt1",
            external_id="e2",
            url="https://youtube.com/watch?v=12345678901",
            canonical_url_hash="u2",
            content_hash="c2",
            title="Recent Nvidia piece",
            published_at_ms=recent_ms,
            ingested_at_ms=recent_ms,
            raw_text="Nvidia Blackwell GPU rack density " * 10,
        )

        ents_old = self.normalizer.normalize([EntityExtraction(entity_type="COMPANY", name="Nvidia", sentiment="NEUTRAL")])
        ents_new = self.normalizer.normalize([EntityExtraction(entity_type="COMPANY", name="Nvidia", sentiment="BULLISH")])

        await self.intel_repo.insert_extraction(
            raw_item_id=r_old,
            extraction=IntelExtractionResult(
                topic="finance",
                importance_score=6,
                stance="NEUTRAL",
                title_zh="旧的英伟达GPU跟踪",
                summary_zh="芯片需求平稳。",
                key_claims=["老款架构库存稳定"],
            ),
            entities=ents_old,
            model_name="test-model",
            prompt_version="v1",
            published_at_ms=old_ms,
            extracted_at_ms=old_ms + 1000,
        )
        new_entry = await self.intel_repo.insert_extraction(
            raw_item_id=r_new,
            extraction=IntelExtractionResult(
                topic="finance",
                importance_score=9,
                stance="BULLISH",
                title_zh="英伟达 Blackwell 芯片机柜放量",
                summary_zh="芯片交付加速，算力需求超预期。",
                key_claims=["NVDA Q4 营收指引上调"],
            ),
            entities=ents_new,
            model_name="test-model",
            prompt_version="v1",
            published_at_ms=recent_ms,
            extracted_at_ms=recent_ms + 1000,
        )

        timeline = await self.query_service.get_entity_timeline("nvidia", days=30, min_score=6, now_ms=now_ms)
        assert timeline is not None
        self.assertEqual(timeline["canonical_id"], "NVDA")
        self.assertEqual(timeline["stance_breakdown"], {"BULLISH": 1, "NEUTRAL": 1})
        self.assertEqual(timeline["entries"][0]["intel_id"], new_entry)
        self.assertIsNone(await self.query_service.get_entity_timeline("UNKNOWN_TICKER", now_ms=now_ms))

        total, items = await self.query_service.search_intel(canonical_id="nvidia", q="芯片")
        self.assertEqual(total, 2)
        self.assertEqual(len(items), 2)

        ask_hits = await self.query_service.retrieve_for_ask("芯片", top_k=5, now_ms=now_ms)
        self.assertEqual(len(ask_hits), 2)
        self.assertEqual(ask_hits[0]["id"], new_entry)

    async def test_plain_date_digest_falls_back_to_latest_edition(self) -> None:
        for run_key, created in (("2026-12-07-am", 1_000), ("2026-12-07-pm", 2_000)):
            await self.digest_repo.commit_synthesized_digest(
                uk_date=run_key,
                window_start_ms=created,
                window_end_ms=created,
                entry_ids=[],
                digest_markdown=f"# {run_key}",
                archive_path=f"daily/{run_key}.md",
                created_at_ms=created,
            )
        latest = await self.query_service.get_latest_digest("2026-12-07")
        self.assertIsNotNone(latest)
        assert latest is not None
        self.assertEqual(latest["uk_date"], "2026-12-07-pm")
        morning = await self.query_service.get_latest_digest("2026-12-07-am")
        assert morning is not None
        self.assertEqual(morning["uk_date"], "2026-12-07-am")

    def test_resolve_canonical_ticker_forms(self) -> None:
        self.assertEqual(self.query_service._resolve_canonical("$NVDA"), "NVDA")
        self.assertEqual(self.query_service._resolve_canonical("nvidia"), "NVDA")
        self.assertEqual(self.query_service._resolve_canonical("LON:BARC"), "BARC.L")
        self.assertEqual(self.query_service._resolve_canonical(" barc.l "), "BARC.L")
        self.assertEqual(self.query_service._resolve_canonical("$"), "$")
        self.assertIsNone(self.query_service._resolve_canonical("   "))

    async def test_recency_fallback_uses_expanded_terms_and_keeps_fts_on_top(self) -> None:
        now_ms = 1_796_540_000_000

        class _StubIntelRepo:
            def __init__(self) -> None:
                self.search_query = ""
                self.query_kwargs: dict[str, object] = {}

            async def search_fts_or_like(self, q: str, limit: int = 30, **period: object) -> list[dict]:
                self.search_query = q
                return [
                    {
                        "id": 1,
                        "bm25_score": -1.25,
                        "published_at_ms": now_ms - 2 * 86_400_000,
                        "importance_score": 5,
                        "title_zh": "芯片与封装",
                        "summary_zh": "先进封装产能扩张。",
                        "entities_text": "",
                    }
                ]

            async def query_intel(self, **kwargs: object) -> tuple[int, list[dict]]:
                self.query_kwargs = kwargs
                return 1, [
                    {
                        "id": 2,
                        "bm25_score": 0.0,
                        "published_at_ms": now_ms - 1 * 86_400_000,
                        "importance_score": 5,
                        "title_zh": "NVDA hits record high",
                        "summary_zh": "Blackwell demand stays strong.",
                        "entities_text": "NVDA",
                    }
                ]

        stub = _StubIntelRepo()
        service = QueryService(
            stub,  # type: ignore[arg-type]
            self.entity_repo,
            self.digest_repo,
            alias_lookup={
                "nvidia": AliasEntry(entity_type="TICKER", canonical_id="NVDA", display_name="NVIDIA"),
                "英伟达": AliasEntry(entity_type="TICKER", canonical_id="NVDA", display_name="NVIDIA"),
            },
        )
        hits = await service.retrieve_for_ask("今天英伟达最新消息", top_k=8, now_ms=now_ms)
        self.assertIn("NVDA", stub.search_query)
        self.assertEqual(stub.query_kwargs["limit"], 50)
        self.assertEqual({h["id"] for h in hits}, {1, 2})
        by_id = {h["id"]: h for h in hits}
        self.assertLess(by_id[2]["rank_score"], by_id[1]["rank_score"])
        self.assertLess(by_id[2]["rank_score"], 0.5)

    async def test_bm25_mapping_band_keeps_like_ahead_of_worst_fts(self) -> None:
        now_ms = 1_796_540_000_000

        class _StubIntelRepo:
            async def search_fts_or_like(self, q: str, limit: int = 30) -> list[dict]:
                _ = (q, limit)
                base = {
                    "published_at_ms": now_ms,
                    "importance_score": 5,
                    "title_zh": "芯片",
                    "summary_zh": "芯片",
                    "entities_text": "",
                }
                return [
                    {**base, "id": 1, "bm25_score": -5.0},
                    {**base, "id": 2, "bm25_score": -1.0},
                    {**base, "id": 3, "bm25_score": 0.0},
                ]

            async def query_intel(self, **kwargs: object) -> tuple[int, list[dict]]:
                _ = kwargs
                return 0, []

        service = QueryService(
            _StubIntelRepo(),  # type: ignore[arg-type]
            self.entity_repo,
            self.digest_repo,
        )
        hits = await service.retrieve_for_ask("芯片", top_k=5, now_ms=now_ms)
        by_id = {h["id"]: h for h in hits}
        self.assertAlmostEqual(by_id[1]["rank_score"], 0.875, places=3)
        self.assertAlmostEqual(by_id[3]["rank_score"], 0.6, places=3)
        self.assertAlmostEqual(by_id[2]["rank_score"], 0.49, places=3)
        self.assertGreater(by_id[1]["rank_score"], by_id[3]["rank_score"])
        self.assertGreater(by_id[3]["rank_score"], by_id[2]["rank_score"])


if __name__ == "__main__":
    unittest.main()
