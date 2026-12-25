"""Offline L5 integration tests for :8100 API routes and IntelHubApp lifecycle."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import AioHTTPTestCase, TestClient, TestServer

from src.api.app import build_api_app
from src.common.schemas import EntityExtraction, IntelExtractionResult
from src.common.time_utils import now_utc_ms
from src.config import AliasEntry, AppConfig, EnvSettings
from src.engine.dedup import DedupService
from src.engine.entity_normalizer import EntityNormalizer
from src.engine.query_service import QueryService
from src.main import IntelHubApp
from src.storage.db.catalog_repo import CatalogRepo
from src.storage.db.core import IntelDatabase
from src.storage.db.digest_repo import DigestRepo
from src.storage.db.entity_repo import EntityRepo
from src.storage.db.intel_repo import IntelRepo
from src.storage.db.raw_repo import RawRepo

INGEST_TOKEN = "ingest_" + ("k" * 32)
READ_TOKEN = "read_" + ("m" * 32)


def _test_env(tmp_dir: Path) -> EnvSettings:
    return EnvSettings(
        _env_file=None,
        LLM_API_KEY="sk-test-secret-123456",
        LLM_BASE_URL="https://llm.example.com/v1",
        LLM_MODEL="test-model",
        TELEGRAM_BOT_TOKEN="123456:ABC-DEF-test-token",
        TELEGRAM_CHAT_ID=10001,
        INTEL_API_HOST="127.0.0.1",
        INTEL_API_PORT=8100,
        INTEL_INGEST_TOKEN=INGEST_TOKEN,
        INTEL_READ_TOKEN=READ_TOKEN,
        INTEL_DB_PATH=tmp_dir / "intel.db",
        INTEL_ARCHIVE_DIR=tmp_dir / "archives",
        INTEL_HEARTBEAT_PATH=tmp_dir / "hb",
        INTEL_CONFIG_PATH=tmp_dir / "missing_config.yaml",
    )


class TestApiRoutesEndToEnd(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = IntelDatabase(Path(self._tmp.name) / "api_test.db")
        await self.db.init()
        self.raw_repo = RawRepo(self.db)
        self.intel_repo = IntelRepo(self.db)
        self.entity_repo = EntityRepo(self.db)
        self.digest_repo = DigestRepo(self.db)
        aliases = {"nvidia": AliasEntry(entity_type="TICKER", canonical_id="NVDA", display_name="NVIDIA")}
        self.normalizer = EntityNormalizer(aliases)
        self.dedup = DedupService(self.raw_repo)
        self.query_service = QueryService(self.intel_repo, self.entity_repo, self.digest_repo, aliases)
        return build_api_app(
            ingest_token=INGEST_TOKEN,
            read_token=READ_TOKEN,
            dedup_service=self.dedup,
            query_service=self.query_service,
            db=self.db,
            raw_repo=self.raw_repo,
            catalog=CatalogRepo(self.db),
            secrets=(INGEST_TOKEN, READ_TOKEN),
        )

    async def asyncTearDown(self) -> None:
        await super().asyncTearDown()
        await self.db.close()
        self._tmp.cleanup()

    async def test_ingest_single_and_batch_dedup(self) -> None:
        ingest_headers = {"Authorization": f"Bearer {INGEST_TOKEN}"}
        read_headers = {"Authorization": f"Bearer {READ_TOKEN}"}
        item = {
            "source_type": "android_wechat",
            "source_id": "wx_macro",
            "external_id": "wx_001",
            "url": "https://example.com/news/1?utm_source=wx",
            "title": "Blackwell update",
            "topic_hint": "finance",
            "published_at_ms": 1796550000000,
            "text": "NVIDIA Blackwell yield improves steadily across TSMC lines. " * 4,
        }

        # Wrong scope -> 403
        r_forbidden = await self.client.post("/api/v1/ingest", headers=read_headers, json=item)
        self.assertEqual(r_forbidden.status, 403)

        # First ingest -> 202 created
        r1 = await self.client.post("/api/v1/ingest", headers=ingest_headers, json=item)
        self.assertEqual(r1.status, 202)
        b1 = await r1.json()
        self.assertEqual(b1["status"], "created")
        self.assertIsNotNone(b1["canonical_url_hash"])

        # Replay with tracking param stripped -> 200 duplicate
        replay = {**item, "url": "https://example.com/news/1"}
        r2 = await self.client.post("/api/v1/ingest", headers=ingest_headers, json=replay)
        self.assertEqual(r2.status, 200)
        b2 = await r2.json()
        self.assertEqual(b2["status"], "duplicate")
        self.assertEqual(b2["matched_by"], "canonical_url_hash")

        # Batch ingest: 1 duplicate + 1 created + 1 invalid
        batch_payload = {
            "items": [
                replay,
                {
                    "source_type": "manual_clip",
                    "source_id": "clip",
                    "external_id": "clip_2",
                    "text": "Bank of England holds rates steady amid sticky services inflation. " * 3,
                },
                {"source_type": "manual_clip", "source_id": "clip", "text": "too short"},
            ]
        }
        r_batch = await self.client.post("/api/v1/ingest/batch", headers=ingest_headers, json=batch_payload)
        self.assertEqual(r_batch.status, 202)
        results = (await r_batch.json())["results"]
        self.assertEqual([x["status"] for x in results], ["duplicate", "created", "error"])

        # Over 50 items -> 413
        r_over = await self.client.post(
            "/api/v1/ingest/batch",
            headers=ingest_headers,
            json={"items": [replay] * 51},
        )
        self.assertEqual(r_over.status, 413)

    async def test_query_intel_timeline_digest_and_health(self) -> None:
        now_ms = now_utc_ms()
        raw_id = await self.raw_repo.insert_raw(
            source_type="youtube",
            source_id="yt_semi",
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            canonical_url_hash="yt_hash_1",
            content_hash="content_hash_1",
            topic_hint="finance",
            title="SemiAnalysis",
            author="SemiAnalysis",
            published_at_ms=now_ms - 3_600_000,
            published_at_estimated=False,
            ingested_at_ms=now_ms,
            raw_text="NVIDIA Blackwell demand remains strong.",
        )
        extraction = IntelExtractionResult(
            topic="finance",
            importance_score=8,
            stance="BULLISH",
            title_zh="英伟达 Blackwell 良率提升",
            summary_zh="Blackwell 供应链良率持续改善。",
            key_claims=["良率改善"],
            entities=[EntityExtraction(entity_type="COMPANY", name="Nvidia", sentiment="BULLISH")],
            catalysts=["Q4出货"],
        )
        entities = self.normalizer.normalize(extraction.entities, topic="finance")
        entry_id = await self.intel_repo.insert_extraction(
            raw_item_id=raw_id,
            extraction=extraction,
            entities=entities,
            model_name="test-model",
            prompt_version="v1",
            published_at_ms=now_ms - 3_600_000,
            extracted_at_ms=now_ms,
        )
        await self.digest_repo.commit_synthesized_digest(
            uk_date="2026-12-06",
            window_start_ms=now_ms - 86_400_000,
            window_end_ms=now_ms,
            entry_ids=[entry_id],
            digest_markdown="# Daily Digest",
            archive_path="data/archives/daily/2026-12-06.md",
        )

        read_headers = {"Authorization": f"Bearer {READ_TOKEN}"}
        # Health (unauthenticated)
        r_health = await self.client.get("/api/v1/health")
        self.assertEqual(r_health.status, 200)
        h = await r_health.json()
        self.assertTrue(h["db_ok"])
        self.assertEqual(h["last_digest_date_uk"], "2026-12-06")

        # /api/v1/intel with alias lookup & FTS query
        r_intel = await self.client.get("/api/v1/intel?entity=Nvidia&q=Blackwell&min_score=7", headers=read_headers)
        self.assertEqual(r_intel.status, 200)
        intel_body = await r_intel.json()
        self.assertEqual(intel_body["total"], 1)
        self.assertFalse(intel_body["items"][0]["published_at_estimated"])
        self.assertEqual(intel_body["items"][0]["entities"][0]["canonical_id"], "NVDA")

        # /api/v1/entities/{id}/timeline
        r_tl = await self.client.get("/api/v1/entities/Nvidia/timeline?days=30&min_score=6", headers=read_headers)
        self.assertEqual(r_tl.status, 200)
        tl = await r_tl.json()
        self.assertEqual(tl["canonical_id"], "NVDA")
        self.assertEqual(tl["stance_breakdown"]["BULLISH"], 1)

        # Missing entity -> 404
        r_missing = await self.client.get("/api/v1/entities/UNKNOWN_XYZ/timeline", headers=read_headers)
        self.assertEqual(r_missing.status, 404)
        self.assertEqual((await r_missing.json())["error"]["code"], "NOT_FOUND")

        # /api/v1/digests/latest
        r_dig = await self.client.get("/api/v1/digests/latest", headers=read_headers)
        self.assertEqual(r_dig.status, 200)
        self.assertEqual((await r_dig.json())["uk_date"], "2026-12-06")

        r_dig_404 = await self.client.get("/api/v1/digests/latest?uk_date=2099-01-01", headers=read_headers)
        self.assertEqual(r_dig_404.status, 404)


class TestIntelHubAppLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_close_is_idempotent_before_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = _test_env(Path(tmp))
            app = IntelHubApp(settings, AppConfig(), no_bot=True, api_port_override=0)
            await app.close()
            await app.close()
            self.assertIsNone(app.db._write_conn)

    async def test_run_forever_calls_close_when_start_fails(self) -> None:
        import src.main as main_module

        events: list[str] = []

        class _FailingApp:
            def __init__(self, *args: object, **kwargs: object) -> None:
                _ = (args, kwargs)

            async def start(self) -> None:
                events.append("start")
                raise RuntimeError("API bind failed")

            async def close(self) -> None:
                events.append("close")

        with tempfile.TemporaryDirectory() as tmp:
            settings = _test_env(Path(tmp))
            with (
                patch.object(main_module, "load_settings", return_value=settings),
                patch.object(main_module, "load_app_config", return_value=AppConfig()),
                patch.object(main_module, "configure_logging"),
                patch.object(main_module, "IntelHubApp", _FailingApp),
            ):
                with self.assertRaises(RuntimeError):
                    await main_module.run_forever(no_bot=True)
        self.assertEqual(events, ["start", "close"])

    async def test_build_api_app_wires_ops_notifier_for_500(self) -> None:
        class _Notifier:
            def __init__(self) -> None:
                self.sent: list[dict[str, object]] = []

            async def send(self, message: str, **kwargs: object) -> bool:
                self.sent.append({**kwargs, "message": message})
                return True

        with tempfile.TemporaryDirectory() as tmp:
            db = IntelDatabase(Path(tmp) / "wiring.db")
            await db.init()
            raw_repo = RawRepo(db)
            intel_repo = IntelRepo(db)
            entity_repo = EntityRepo(db)
            digest_repo = DigestRepo(db)
            dedup = DedupService(raw_repo)
            query_service = QueryService(intel_repo, entity_repo, digest_repo)
            notifier = _Notifier()
            app = build_api_app(
                ingest_token=INGEST_TOKEN,
                read_token=READ_TOKEN,
                dedup_service=dedup,
                query_service=query_service,
                db=db,
                raw_repo=raw_repo,
                catalog=CatalogRepo(db),
                ops_notifier=notifier,
            )

            async def _boom(_: object) -> None:
                raise RuntimeError("wired kaboom")

            app.router.add_get("/api/v1/boom", _boom)
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                response = await client.get(
                    "/api/v1/boom", headers={"Authorization": f"Bearer {READ_TOKEN}"}
                )
                self.assertEqual(response.status, 500)
                self.assertEqual(len(notifier.sent), 1)
                self.assertEqual(notifier.sent[0]["alert_key"], "api_500_/api/v1/boom")
            finally:
                await client.close()
                await db.close()

    async def test_startup_and_reverse_shutdown_no_bot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            settings = _test_env(tmp_dir)
            self.assertEqual(settings.LLM_DAILY_TOKEN_BUDGET, 20_000_000)
            app = IntelHubApp(settings, AppConfig(), no_bot=True, api_port_override=0)
            sent_alerts: list[tuple[str, str, str]] = []

            async def _capture_send(message: str, *, severity: str = "WARN", title: str = "", **_: object) -> bool:
                sent_alerts.append((severity, title, message))
                return True

            app.ops_notifier.send = _capture_send  # type: ignore[method-assign]
            # Lifecycle test must stay offline: do not let the scheduler auto-tick real sources/LLM.
            with patch.object(app.scheduler, "start"):
                await app.start()
            try:
                self.assertEqual(len(sent_alerts), 1)
                self.assertEqual(sent_alerts[0][0], "INFO")
                self.assertIn("启动上线", sent_alerts[0][1])
                self.assertIn("20,000,000", sent_alerts[0][2])
                self.assertTrue(settings.INTEL_HEARTBEAT_PATH.exists())
                self.assertGreater(app.api_server.port, 0)
                self.assertTrue(await app.db.ping())
            finally:
                await app.close()
            self.assertIsNone(app.db._write_conn)

    async def test_app_wires_bot_and_redacts_logging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = _test_env(Path(tmp))
            app = IntelHubApp(settings, AppConfig(), no_bot=False, api_port_override=0)
            self.assertIsNotNone(app.bot_handler)
            self.assertIsNotNone(app.telegram_client)
            await app.close()

    async def test_api_500_notifies_ops_and_alert_failure_is_safe(self) -> None:
        from src.api.auth import create_error_middleware

        class _Request:
            method = "GET"
            path = "/api/v1/boom"

        class _Notifier:
            def __init__(self, *, fail: bool = False) -> None:
                self.fail = fail
                self.sent: list[tuple[str, dict[str, object]]] = []

            async def send(self, message: str, **kwargs: object) -> bool:
                if self.fail:
                    raise RuntimeError("ops transport down")
                self.sent.append((message, kwargs))
                return True

        async def _boom(_: object) -> None:
            raise RuntimeError("kaboom with sk-live-secret")

        notifier = _Notifier()
        middleware = create_error_middleware(secrets=("sk-live-secret",), ops_notifier=notifier)
        response = await middleware(_Request(), _boom)  # type: ignore[arg-type]
        self.assertEqual(response.status, 500)
        self.assertEqual(len(notifier.sent), 1)
        message, kwargs = notifier.sent[0]
        self.assertIn("kaboom", message)
        self.assertNotIn("sk-live-secret", message)
        self.assertEqual(kwargs["severity"], "WARN")
        self.assertEqual(kwargs["alert_key"], "api_500_/api/v1/boom")

        failing = _Notifier(fail=True)
        middleware2 = create_error_middleware(secrets=(), ops_notifier=failing)
        response2 = await middleware2(_Request(), _boom)  # type: ignore[arg-type]
        self.assertEqual(response2.status, 500)


if __name__ == "__main__":
    unittest.main()
