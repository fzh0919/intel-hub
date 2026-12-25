"""0.9.0: the API reaches the whole archive, pages without gaps and matches docs/openapi.json."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any

from aiohttp.test_utils import AioHTTPTestCase

from src.api.app import build_api_app
from src.api.openapi import build_openapi
from src.api.routes import ENDPOINTS
from src.common.schemas import IntelExtractionResult
from src.common.time_utils import ms_to_uk_date, now_utc_ms
from src.engine.dedup import DedupService
from src.engine.query_service import QueryService
from src.storage.db.catalog_repo import CatalogRepo
from src.storage.db.core import IntelDatabase
from src.storage.db.digest_repo import DigestRepo
from src.storage.db.entity_repo import EntityRepo
from src.storage.db.event_repo import EventRepo
from src.storage.db.intel_repo import IntelRepo
from src.storage.db.raw_repo import RawRepo
from src.storage.db.story_repo import StoryRepo

ROOT = Path(__file__).resolve().parents[1]
READ = {"Authorization": "Bearer " + "r" * 36}


class ArchiveApiTests(AioHTTPTestCase):
    async def get_application(self) -> Any:
        self.db = IntelDatabase(":memory:")
        await self.db.init()
        self.raw, self.intel, self.digests = RawRepo(self.db), IntelRepo(self.db), DigestRepo(self.db)
        self.stories, self.events = StoryRepo(self.db), EventRepo(self.db)
        query = QueryService(self.intel, EntityRepo(self.db), self.digests, {}, self.stories, self.events)
        return build_api_app(
            ingest_token="i" * 36, read_token="r" * 36, dedup_service=DedupService(self.raw), query_service=query,
            db=self.db, raw_repo=self.raw, catalog=CatalogRepo(self.db))

    async def asyncTearDown(self) -> None:
        await super().asyncTearDown()
        await self.db.close()

    async def get(self, path: str, status: int = 200) -> dict[str, Any]:
        response = await self.client.get(f"/api/v1{path}", headers=READ)
        self.assertEqual(response.status, status, await response.text())
        body: dict[str, Any] = await response.json()
        return body

    async def add_entry(self, number: int, *, published: int | None = None) -> int:
        raw_id = await self.raw.insert_raw(
            source_type="rss", source_id="s", url=f"https://a.com/{number}", title="t", raw_text="x" * 60,
            published_at_ms=number, ingested_at_ms=number)
        extraction = IntelExtractionResult(
            topic="finance", importance_score=8, stance="NEUTRAL", title_zh=f"第 {number} 条", summary_zh="摘要。", key_claims=["一"])
        entry_id = await self.intel.insert_extraction(
            raw_item_id=raw_id, extraction=extraction, entities=[], published_at_ms=published or number, extracted_at_ms=number,
            model_name="m", prompt_version="v")
        return int(entry_id)

    async def add_issue(self, key: str) -> None:
        await self.digests.commit_synthesized_digest(
            uk_date=key, window_start_ms=1, window_end_ms=2, entry_ids=[], digest_markdown=f"# {key}", archive_path="/app/secret",
            telegram_chunks=["x"])
        await self.stories.replace_run_stories(key, key[:10], "evening" if key.endswith("pm") else "morning", [{
            "story_code": "E1", "topic": "finance", "headline": f"标题 {key}", "facts_text": "事实。", "storyline_key": "line",
            "entry_ids": [1], "web_sources": [{"label": "Reuters", "url": "https://reuters.com/1"}],
            "enrichment_stats": {"evidence": {"level": "multiple", "publishers": ["a.com"], "removed": 0}}}])

    async def test_pages_neither_repeat_nor_skip_when_data_arrives_in_between(self) -> None:
        expected = [await self.add_entry(number) for number in range(1, 8)]
        seen: list[int] = []
        cursor = ""
        while True:
            page = await self.get(f"/entries?limit=3&cursor={cursor}")
            seen += [item["id"] for item in page["items"]]
            if page["next_cursor"] is None:
                break
            cursor = str(page["next_cursor"])
            await self.add_entry(100 + len(seen), published=5)  # would shift every page that counts positions
        self.assertEqual(seen, sorted(expected, reverse=True))

    async def test_an_issue_can_be_rebuilt(self) -> None:
        for key in ("2026-12-23-pm", "2026-12-24-am", "2026-12-24-pm"):
            await self.add_issue(key)
        first = await self.get("/digests?limit=2")
        self.assertEqual([row["issue_key"] for row in first["items"]], ["2026-12-24-pm", "2026-12-24-am"])
        second = await self.get(f"/digests?limit=2&cursor={first['next_cursor']}")
        self.assertEqual(([row["issue_key"] for row in second["items"]], second["next_cursor"]), (["2026-12-23-pm"], None))
        self.assertEqual(len((await self.get("/digests?edition=am"))["items"]), 1)
        issue = await self.get("/digests/2026-12-24-pm")
        story = issue["stories"][0]
        self.assertEqual((issue["issue_date"], issue["edition"], story["facts"]), ("2026-12-24", "pm", "事实。"))
        self.assertEqual(story["evidence"], {"level": "multiple", "publishers": ["a.com"]})
        self.assertNotIn("/app/secret", json.dumps(issue))
        self.assertEqual(len((await self.get("/stories?storyline=line&since_date=2026-12-24"))["items"]), 2)
        await self.get("/digests/2026-01-01-pm", 404)

    async def test_events_list_their_reports(self) -> None:
        ids = [await self.add_entry(number) for number in (1, 2)]
        event = await self.events.link(ids[0], None, title="降息", topic="finance", published_at_ms=1)
        await self.events.link(ids[1], event, title="降息", topic="finance", published_at_ms=2)
        self.assertEqual((await self.get("/events"))["items"][0]["reports"], 2)
        self.assertEqual([row["intel_id"] for row in (await self.get(f"/events/{event}"))["entries"]], ids)
        await self.get("/events/99", 404)
        await self.get("/events/x", 400)

    async def test_reviews_sources_and_usage(self) -> None:
        await self.digests.save_weekly_review(
            week_key="2026-W51", item_count=1, review_markdown="# x", archive_path="p", telegram_chunks=["x"], review={"threads": []})
        self.assertEqual((await self.get("/weekly"))["items"][0]["week_key"], "2026-W51")
        self.assertEqual((await self.get("/weekly/2026-W51"))["review"], {"threads": []})
        await self.get("/weekly/2026-W01", 404)
        self.assertEqual((await self.get("/sources/health"))["items"], [])
        now = now_utc_ms()

        for success in (True, False):
            await self.digests.log_llm_usage(
                uk_date=ms_to_uk_date(now), stage="qa", model_name="m", prompt_tokens=10, cached_tokens=0, output_tokens=5,
                latency_ms=1, success=success, error_code=None, created_at_ms=now)
        row = (await self.get("/usage?days=1"))["items"][0]
        self.assertEqual((row["calls"], row["failures"], row["prompt_tokens"]), (2, 1, 20))

    async def test_bad_parameters_name_the_parameter(self) -> None:
        for path, name in (
            ("/entries?limit=0", "limit"), ("/entries?cursor=x", "cursor"), ("/stories?topic=nope", "topic"),
            ("/digests?cursor=1", "cursor"), ("/usage?days=9999", "days"), ("/intel?entity_type=x", "entity_type")):
            self.assertIn(f"'{name}'", (await self.get(path, 400))["error"]["message"])

    async def test_every_endpoint_asks_for_its_own_token(self) -> None:
        for endpoint in ENDPOINTS:
            path = endpoint.path.replace("{canonical_id}", "X").replace("{issue_key}", "x").replace("{event_id}", "1").replace("{week_key}", "x")
            response = await self.client.request(endpoint.method, path)
            self.assertEqual(response.status, 200 if path.endswith("/health") and "sources" not in path else 401, path)


class OpenApiTests(unittest.TestCase):
    def test_the_file_matches_the_code(self) -> None:
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/build_openapi.py"), "--check"], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_every_reference_resolves(self) -> None:
        document = build_openapi()
        known = {f"#/components/schemas/{name}" for name in document["components"]["schemas"]}
        text = json.dumps(document)
        self.assertEqual({part.split('"')[0] for part in text.split('"$ref": "')[1:]} - known, set())
        self.assertEqual(set(document["paths"]), {endpoint.path for endpoint in ENDPOINTS})


if __name__ == "__main__":
    unittest.main()
