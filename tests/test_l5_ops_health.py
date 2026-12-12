"""Offline L5 tests for split-token API auth, body validation, ops-notify, and healthcheck."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from src.api.auth import (
    IngestRateGuard,
    TokenAuthenticator,
    create_auth_middleware,
    create_error_middleware,
    parse_json_body,
)
from src.common.schemas import IngestBatchRequest, IngestItemRequest
from src.healthcheck import check_heartbeat, run_healthcheck, write_heartbeat
from src.ops_notifier import OpsNotifier

INGEST_TOKEN = "ingest_" + ("x" * 32)
READ_TOKEN = "read_" + ("y" * 32)


class TestApiAuthAndParsing(AioHTTPTestCase):
    async def get_application(self) -> web.Application:
        auth = TokenAuthenticator(INGEST_TOKEN, READ_TOKEN)
        app = web.Application(
            middlewares=[
                create_error_middleware(secrets=(INGEST_TOKEN, READ_TOKEN)),
                create_auth_middleware(auth),
            ]
        )
        guard = IngestRateGuard(max_requests=5, window_sec=60.0)

        async def health(_request: web.Request) -> web.Response:
            return web.json_response({"status": "ok", "db_ok": True})

        async def ingest(request: web.Request) -> web.Response:
            guard.check_or_raise()
            item = await parse_json_body(request, IngestItemRequest, max_bytes=1024)
            return web.json_response({"status": "created", "source_id": item.source_id}, status=202)

        async def ingest_batch(request: web.Request) -> web.Response:
            batch = await parse_json_body(request, IngestBatchRequest, max_bytes=65536)
            return web.json_response({"count": len(batch.items)}, status=202)

        async def intel(_request: web.Request) -> web.Response:
            return web.json_response({"items": []})

        app.router.add_get("/api/v1/health", health)
        app.router.add_post("/api/v1/ingest", ingest)
        app.router.add_post("/api/v1/ingest/batch", ingest_batch)
        app.router.add_get("/api/v1/intel", intel)
        return app

    async def test_health_is_public_and_tokens_enforced(self) -> None:
        resp = await self.client.get("/api/v1/health")
        self.assertEqual(resp.status, 200)

        # Missing or invalid token -> 401
        for headers in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer wrong_token"}):
            r = await self.client.get("/api/v1/intel", headers=headers)
            self.assertEqual(r.status, 401)
            body = await r.json()
            self.assertEqual(body["error"]["code"], "UNAUTHORIZED")

        # Cross-scope misuse -> 403
        r_ingest_on_read = await self.client.get(
            "/api/v1/intel",
            headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
        )
        self.assertEqual(r_ingest_on_read.status, 403)
        self.assertEqual((await r_ingest_on_read.json())["error"]["code"], "FORBIDDEN_SCOPE")

        r_read_on_ingest = await self.client.post(
            "/api/v1/ingest",
            headers={"Authorization": f"Bearer {READ_TOKEN}"},
            json={},
        )
        self.assertEqual(r_read_on_ingest.status, 403)
        self.assertEqual((await r_read_on_ingest.json())["error"]["code"], "FORBIDDEN_SCOPE")

        # Valid read token -> 200
        r_ok = await self.client.get(
            "/api/v1/intel",
            headers={"Authorization": f"bearer {READ_TOKEN}"},
        )
        self.assertEqual(r_ok.status, 200)

    async def test_ingest_validation_and_413_payload_limit(self) -> None:
        headers = {"Authorization": f"Bearer {INGEST_TOKEN}"}
        valid = {
            "source_type": "android_wechat",
            "source_id": "wx_macro",
            "external_id": "ext_1",
            "text": "Valid body content " * 5,
        }
        r_ok = await self.client.post("/api/v1/ingest", headers=headers, json=valid)
        self.assertEqual(r_ok.status, 202)

        # Schema error (missing url & external_id) -> 400 INVALID_PAYLOAD
        bad = {"source_type": "android_wechat", "source_id": "wx_macro", "text": "Valid body content " * 5}
        r_bad = await self.client.post("/api/v1/ingest", headers=headers, json=bad)
        self.assertEqual(r_bad.status, 400)
        self.assertEqual((await r_bad.json())["error"]["code"], "INVALID_PAYLOAD")

        # Body > max_bytes -> 413 PAYLOAD_TOO_LARGE
        huge = {**valid, "text": "X" * 2000}
        r_huge = await self.client.post("/api/v1/ingest", headers=headers, json=huge)
        self.assertEqual(r_huge.status, 413)
        self.assertEqual((await r_huge.json())["error"]["code"], "PAYLOAD_TOO_LARGE")

        # Batch > 50 items -> 413 PAYLOAD_TOO_LARGE
        r_batch = await self.client.post(
            "/api/v1/ingest/batch",
            headers=headers,
            json={"items": [valid] * 51},
        )
        self.assertEqual(r_batch.status, 413)
        self.assertEqual((await r_batch.json())["error"]["code"], "PAYLOAD_TOO_LARGE")

    async def test_rate_guard_triggers_429(self) -> None:
        headers = {"Authorization": f"Bearer {INGEST_TOKEN}"}
        for _ in range(5):
            r = await self.client.post("/api/v1/ingest", headers=headers, data=b"{}")
            self.assertEqual(r.status, 400)
        r_limited = await self.client.post("/api/v1/ingest", headers=headers, data=b"{}")
        self.assertEqual(r_limited.status, 429)
        self.assertEqual((await r_limited.json())["error"]["code"], "RATE_LIMITED")


class TestOpsNotifier(unittest.IsolatedAsyncioTestCase):
    async def test_noop_when_url_empty(self) -> None:
        notifier = OpsNotifier(notify_url="")
        sent = await notifier.send("ignored", alert_key="k1")
        self.assertFalse(sent)
        await notifier.close()

    async def test_payload_redaction_and_cooldown(self) -> None:
        captured: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(
                {
                    "auth": request.headers.get("Authorization"),
                    "body": json.loads(request.content.decode("utf-8")),
                }
            )
            return httpx.Response(200, json={"ok": True})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        notifier = OpsNotifier(
            notify_url="http://ops-notify:8000/alert",
            notify_token="ops-secret-token-123",
            secrets=("sk-live-secret-9999", "ops-secret-token-123"),
            client=client,
        )
        ok1 = await notifier.send(
            "Failure calling key sk-live-secret-9999",
            severity="CRITICAL",
            alert_key="llm_401",
            title="Key sk-live-secret-9999 failed",
            cooldown_sec=600,
        )
        ok2 = await notifier.send("Duplicate within cooldown", alert_key="llm_401", cooldown_sec=600)
        self.assertTrue(ok1)
        self.assertFalse(ok2)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["auth"], "Bearer ops-secret-token-123")
        body = captured[0]["body"]
        assert isinstance(body, dict)
        self.assertEqual(body["service"], "intel-hub")
        self.assertNotIn("sk-live-secret-9999", str(body))
        self.assertIn("[REDACTED]", str(body["message"]))
        await client.aclose()

    async def test_http_failure_graceful(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="internal error")

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        notifier = OpsNotifier(notify_url="http://ops-notify:8000/alert", client=client)
        self.assertFalse(await notifier.send("alert"))
        await client.aclose()


class TestHealthcheck(unittest.TestCase):
    def test_heartbeat_fresh_and_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hb = Path(tmp) / "hb"
            self.assertFalse(check_heartbeat(hb)[0])
            write_heartbeat(hb, timestamp_sec=1000.0)
            self.assertTrue(check_heartbeat(hb, max_age_sec=180.0, now_sec=1100.0)[0])
            self.assertFalse(check_heartbeat(hb, max_age_sec=180.0, now_sec=1200.0)[0])

    def test_run_healthcheck_against_local_http_server(self) -> None:
        state = {"status": 200, "db_ok": True}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.send_response(state["status"])
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"status": "ok", "db_ok": state["db_ok"]}).encode("utf-8"))

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/api/v1/health"
            with tempfile.TemporaryDirectory() as tmp:
                hb = Path(tmp) / "hb"
                write_heartbeat(hb, timestamp_sec=time.time())
                self.assertEqual(run_healthcheck(hb, url), 0)

                state["db_ok"] = False
                self.assertEqual(run_healthcheck(hb, url), 1)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
