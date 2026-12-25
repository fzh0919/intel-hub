"""Batch scoring, reprints and grouping of reports by event."""

from __future__ import annotations

import unittest
from typing import Any

from src.common.fingerprint import is_reprint, may_match, simhash
from src.common.schemas import EntityExtraction, IntelExtractionResult, NormalizedEntity, TriageResult
from src.common.time_utils import now_utc_ms
from src.engine.event_linker import EventLinker, describes_other_event
from src.engine.event_pool import EventAwareIntelRepo, with_related
from src.engine.query_service import QueryService
from src.pipeline.llm_client import SchemaValidationError
from src.pipeline.triage import run_triage_batch
from src.pipeline.worker import BackgroundWorker
from src.storage.db.core import IntelDatabase
from src.storage.db.event_repo import EventRepo
from src.storage.db.intel_repo import IntelRepo
from src.storage.db.raw_repo import RawRepo

DAY_MS = 86_400_000
ARTICLE = " ".join(
    f"Paragraph {n}: the regulator said lender number {n * 7} must hold {n * 3} percent more capital by spring."
    for n in range(12))
OTHER_ARTICLE = " ".join(
    f"Chapter {n}: engineers described cooling loop {n * 11} of the new data centre in rainy weather." for n in range(12))


class FingerprintTest(unittest.TestCase):
    def test_reprint_with_new_intro_is_recognised(self) -> None:
        reprint = "By our staff. " + ARTICLE + " Read more on our site."
        first, second, other = simhash(ARTICLE), simhash(reprint), simhash(OTHER_ARTICLE)
        assert first is not None and second is not None and other is not None
        self.assertTrue(may_match(first, second))
        self.assertTrue(is_reprint(ARTICLE, reprint))
        self.assertFalse(is_reprint(ARTICLE, OTHER_ARTICLE))
        self.assertIsNone(simhash("too short"))

    def test_quoting_a_part_is_not_a_reprint(self) -> None:
        self.assertFalse(is_reprint(ARTICLE, ARTICLE[:300] + OTHER_ARTICLE))


class ContradictionTest(unittest.TestCase):
    def test_numbers_and_directions(self) -> None:
        self.assertTrue(describes_other_event("Fed 加息 25 个基点", "Fed 加息 50 个基点"))
        self.assertTrue(describes_other_event("ECB 宣布加息", "ECB 宣布降息"))
        self.assertFalse(describes_other_event("Fed 降息 25 个基点", "Fed 宣布降息 25 个基点"))
        self.assertFalse(describes_other_event("Fed 降息 25 个基点", "Fed 宣布降息"))


class BatchLLM:
    """Answers batch scoring with a fixed payload and single scoring with a fixed score."""

    def __init__(self, items: Any) -> None:
        self.items = items
        self.stages: list[str] = []

    async def complete_json(self, *, schema_cls: Any, stage: str, **_: Any) -> Any:
        self.stages.append(schema_cls.__name__)
        if schema_cls is TriageResult:
            return TriageResult(keep=True, importance_score=9, topic="tech_ai", reason="single")
        if isinstance(self.items, Exception):
            raise self.items
        return schema_cls(items=self.items)


def _score(item: int, score: int = 7) -> dict[str, Any]:
    return {"item": item, "keep": True, "importance_score": score, "topic": "tech_ai", "reason": "ok"}


ROWS = [{"id": 10 + n, "title": f"T{n}", "raw_text": "x" * 50, "topic_hint": "tech_ai"} for n in range(4)]


class BatchTriageTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_clean_answers_are_used(self) -> None:
        answer = [_score(1), _score(2, 99), _score(3), _score(3, 4), _score(17), "noise"]
        scored = await run_triage_batch(BatchLLM(answer), ROWS)  # type: ignore[arg-type]
        self.assertEqual(list(scored), [10])

    async def test_failed_batch_is_empty(self) -> None:
        llm = BatchLLM(SchemaValidationError("bad"))
        self.assertEqual(await run_triage_batch(llm, ROWS), {})  # type: ignore[arg-type]


class EventCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.db = IntelDatabase(":memory:")
        await self.db.init()
        self.addAsyncCleanup(self.db.close)
        self.raw, self.intel, self.events = RawRepo(self.db), IntelRepo(self.db), EventRepo(self.db)
        self.linker = EventLinker(self.events)
        self.now = now_utc_ms()

    async def add_raw(self, source: str, text: str = ARTICLE, title: str = "Capital rules") -> dict[str, Any]:
        raw_id, _, _ = await self.raw.insert_raw_if_new(
            source_type="rss", source_id=source, external_id=f"{source}-{title}-{len(text)}", title=title, author=None,
            url=f"https://{source}.example/{abs(hash((title, text)))}", published_at_ms=self.now, raw_text=text,
            topic_hint="finance", ingested_at_ms=self.now)
        return {"id": raw_id, "raw_text": text, "published_at_ms": self.now}

    async def add_entry(
        self, source: str, headline: str, *, score: int = 7, text: str = ARTICLE, link: bool = True
    ) -> int:
        row = await self.add_raw(source, text, headline)
        extraction = IntelExtractionResult(
            topic="finance", importance_score=score, stance="INFO", title_zh=headline, summary_zh=headline + "。",
            key_claims=["claim"],
            entities=[EntityExtraction(name="NVIDIA", entity_type="COMPANY", sentiment="NEUTRAL", confidence=0.9)])
        entities = [NormalizedEntity(
            canonical_id="NVDA", display_name="NVIDIA", entity_type="COMPANY", sentiment="NEUTRAL", confidence=0.9)]
        entry_id = await self.intel.insert_extraction(
            raw_item_id=row["id"], extraction=extraction, entities=entities, model_name="m",
            prompt_version="v1", published_at_ms=self.now, extracted_at_ms=self.now)
        await self.raw.mark_extracted(row["id"])
        if link:
            await self.linker.link_entry(entry_id, title=headline, topic="finance", entities=entities, row=row)
        return entry_id


class EventLinkingTest(EventCase):
    async def test_reprint_reuses_extraction_and_event(self) -> None:
        original = await self.add_entry("wire", "NVIDIA 发布新芯片")
        row = await self.add_raw("portal", "Portal desk. " + ARTICLE, "Same story elsewhere")
        copy = await self.linker.reuse_extraction(row, prompt_version="v1")
        assert copy is not None
        reports = (await self.events.siblings([original]))[original]
        self.assertEqual([(r["id"], r["reprint_of"]) for r in reports], [(original, None), (copy, original)])
        self.assertEqual(await self.linker.reuse_extraction(row, prompt_version="v1"), copy)
        self.assertEqual((await self.raw.count_by_status()).get("EXTRACTED"), 2)

    async def test_changed_prompt_version_extracts_again(self) -> None:
        await self.add_entry("wire", "NVIDIA 发布新芯片")
        row = await self.add_raw("portal", "Portal desk. " + ARTICLE, "Same")
        self.assertIsNone(await self.linker.reuse_extraction(row, prompt_version="v2"))

    async def test_same_event_is_joined_and_others_stay_apart(self) -> None:
        first = await self.add_entry("a", "NVIDIA 发布 Rubin 新一代芯片")
        same = await self.add_entry("b", "NVIDIA 正式发布 Rubin 新一代芯片", text=OTHER_ARTICLE)
        other = await self.add_entry("c", "NVIDIA 遭欧盟反垄断调查", text="z" * 500)
        siblings = await self.events.siblings([first, other])
        self.assertEqual([r["id"] for r in siblings[first]], [first, same])
        self.assertEqual([r["id"] for r in siblings[other]], [other])

    async def test_split_undoes_a_merge_once(self) -> None:
        first = await self.add_entry("a", "NVIDIA 发布 Rubin 新一代芯片")
        second = await self.add_entry("b", "NVIDIA 正式发布 Rubin 新一代芯片", text=OTHER_ARTICLE)
        query = QueryService(self.intel, None, None, event_repo=self.events)  # type: ignore[arg-type]
        self.assertTrue(await query.split_report(second))
        self.assertFalse(await query.split_report(second))
        self.assertEqual([r["id"] for r in await query.list_reports(first)], [first])

    async def test_pool_offers_one_candidate_per_event(self) -> None:
        low = await self.add_entry("a", "NVIDIA 发布 Rubin 新一代芯片", score=6)
        high = await self.add_entry("b", "NVIDIA 正式发布 Rubin 新一代芯片", score=9, text=OTHER_ARTICLE)
        unlinked = await self.add_entry("c", "NVIDIA 旧条目", text="z" * 500, link=False)
        pool = EventAwareIntelRepo(self.intel, self.events)
        rows = [r for topic in (await pool.fetch_recent_by_topic(since_ms=self.now - DAY_MS)).values() for r in topic]
        self.assertEqual({r["id"]: r["related_ids"] for r in rows}, {high: [low], unlinked: []})
        self.assertEqual(with_related([high], {r["id"]: r for r in rows}), [high, low])


class WorkerBatchTest(EventCase):
    async def test_missing_items_are_scored_alone(self) -> None:
        for n in range(3):
            await self.add_raw(f"s{n}", f"{n} {ARTICLE}", f"title {n}")
        llm = BatchLLM([_score(1, 2), _score(2, 7)])
        worker = BackgroundWorker(
            raw_repo=self.raw, intel_repo=self.intel, entity_normalizer=None, llm_client=llm,  # type: ignore[arg-type]
            rate_limiter=None, triage_min_score=6, prompt_version="v1", model_name="m",  # type: ignore[arg-type]
            triage_request_size=8)
        await worker._process_triage_batch(limit=10)
        self.assertEqual(llm.stages, ["TriageBatchResult", "TriageResult"])
        counts = await self.raw.count_by_status()
        self.assertEqual((counts["TRIAGED"], counts["REJECTED"]), (2, 1))


class RetentionTest(EventCase):
    async def test_cited_texts_are_kept_longer(self) -> None:
        cited = await self.add_entry("a", "NVIDIA 发布新芯片")
        await self.add_entry("b", "NVIDIA 遭调查", text=OTHER_ARTICLE)
        async with self.db.write_tx() as conn:
            conn.execute("UPDATE intel_entries SET digest_id = '2026-01-01' WHERE id = ?", (cited,))
        self.assertEqual((await self.db.maintenance(7, now_ms=self.now + 10 * DAY_MS))["pruned_rows"], 1)
        self.assertEqual(await self.events.recent_fingerprints(0), [])
        self.assertEqual((await self.db.maintenance(7, now_ms=self.now + 91 * DAY_MS))["pruned_rows"], 1)


if __name__ == "__main__":
    unittest.main()
