"""Offline unit tests for L5 Telegram Bot (Long Polling, auth, commands) and Scheduler."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from src.bot.handlers import BotHandler
from src.bot.telegram_client import TelegramClient, TelegramConflictError
from src.collectors.base import SSRFError
from src.common.schemas import CollectedItem, SourceHealthRecord
from src.config import EnvSettings, PipelineConfig
from src.engine.rate_limiter import RateLimiter
from src.pipeline.llm_client import LLMClient
from tests.helpers import make_commands, make_registry, make_scheduler, tick_all


def _make_settings(tmp_dir: Path) -> EnvSettings:
    return EnvSettings(
        LLM_API_KEY="sk-test-valid-key-1234567890",
        LLM_BASE_URL="https://llm.example.com/v1",
        LLM_MODEL="test-model",
        TELEGRAM_BOT_TOKEN="123456:ABCDEF_valid_bot_token",
        TELEGRAM_CHAT_ID=987654321,
        INTEL_INGEST_TOKEN="i" * 36,
        INTEL_READ_TOKEN="r" * 36,
        INTEL_HEARTBEAT_PATH=tmp_dir / "intel_hub.heartbeat",
        INTEL_DB_PATH=tmp_dir / "intel.db",
        INTEL_ARCHIVE_DIR=tmp_dir / "archives",
        RAW_TEXT_RETENTION_DAYS=90,
    )


class FakeCollectorManager:
    def __init__(self) -> None:
        self.collect_calls: list[int | None] = []
        self.fail_ssrf = False

    async def collect_all(self, *, now_ms: int | None = None) -> dict[str, int]:
        self.collect_calls.append(now_ms)
        return {"sources_checked": 2, "created": 3, "duplicate": 1, "failed": 0, "cooldown": 0}

    async def fetch_and_ingest_url(
        self, raw_url: str, *, topic_hint: str = "general", source_id: str = "telegram_adhoc", now_ms: int | None = None
    ) -> tuple[CollectedItem, tuple[str, int, str | None]]:
        _ = (source_id, now_ms)
        if self.fail_ssrf:
            raise SSRFError("blocked private IP 127.0.0.1")
        item = CollectedItem(
            source_type="url",
            source_id="telegram_adhoc",
            url=raw_url,
            title="Test <Article> & Notes",
            topic_hint=topic_hint,  # type: ignore[arg-type]
            published_at_ms=1796550000000,
            raw_text="Body " * 40,
        )
        return item, ("created", 42, None)


class FakeRawRepo:
    async def list_health(self) -> list[SourceHealthRecord]:
        return [
            SourceHealthRecord(
                source_id="hn_frontpage",
                source_type="hn",
                last_success_at_ms=1796550000000,
                consecutive_failures=0,
                items_ingested_total=12,
            ),
            SourceHealthRecord(
                source_id="rss_broken_sample",
                source_type="rss",
                consecutive_failures=2,
                last_error="HTTP 403 from https://example.org/rss",
                items_ingested_total=0,
            ),
        ]

    async def count_by_status(self) -> dict[str, int]:
        return {"PENDING": 2, "TRIAGED": 1, "EXTRACTED": 10, "REJECTED": 5, "FAILED": 0}


class FakeDb:
    async def backup(self, day: str) -> None:
        _ = day

    def __init__(self) -> None:
        self.maintenance_calls: list[int] = []

    async def db_size_bytes(self) -> int:
        return 2 * 1024 * 1024

    async def maintenance(self, *, retention_days: int = 90) -> dict[str, int]:
        self.maintenance_calls.append(retention_days)
        return {"pruned_rows": 4}


class FakeQueryService:
    def __init__(self, digest_repo: Any) -> None:
        self._digest_repo = digest_repo

    async def merge_stats(self, since_ms: int) -> dict[str, int]:
        return {"entries": 4, "events": 3, "reprints": 1}

    async def get_latest_digest(self, uk_date: str | None = None) -> dict[str, Any] | None:
        return await self._digest_repo.get_digest(uk_date)

    async def get_entity_timeline(
        self, canonical_id: str, *, days: int = 30, min_score: int = 1, limit: int = 10
    ) -> dict[str, Any] | None:
        _ = (days, min_score, limit)
        if canonical_id.upper() != "NVDA":
            return None
        return {
            "canonical_id": "NVDA",
            "stance_breakdown": {"BULLISH": 2},
            "entries": [
                {
                    "title_zh": "NVDA <Q4> 财报前瞻",
                    "url": "https://example.com/nvda",
                    "published_at_ms": 1796550000000,
                    "stance": "BULLISH",
                    "importance_score": 9,
                }
            ],
        }

    async def retrieve_for_ask(self, query: str, top_k: int = 8) -> list[dict[str, Any]]:
        _ = (query, top_k)
        return [
            {
                "id": 1,
                "title_zh": "NVDA 良率追踪",
                "published_at_ms": 1796550000000,
                "stance": "BULLISH",
                "summary_zh": "良率稳步提升",
                "url": "https://example.com/nvda",
            }
        ]


class FakeIntelAndDigestRepos:
    def __init__(self) -> None:
        self.digests: dict[str, dict[str, Any]] = {}
        self.weekly: dict[str, dict[str, Any]] = {}

    async def get_usage_since(self, since_ms: int) -> dict[str, int]:
        _ = since_ms
        return {"requests": 5, "prompt_tokens": 1000, "output_tokens": 500, "total_tokens": 1500}

    async def log_llm_usage(self, **kwargs: Any) -> None:
        _ = kwargs

    async def get_digest(self, uk_date: str | None = None) -> dict[str, Any] | None:
        if uk_date is not None:
            return self.digests.get(uk_date)
        return next(iter(self.digests.values()), None)

    async def commit_synthesized_digest(self, **kwargs: Any) -> None:
        chunks = kwargs.get("telegram_chunks") or []
        self.digests[kwargs["uk_date"]] = {
            "uk_date": kwargs["uk_date"],
            "status": "SYNTHESIZED",
            "item_count": len(kwargs["entry_ids"]),
            "digest_markdown": kwargs["digest_markdown"],
            "archive_path": kwargs["archive_path"],
            "telegram_chunks_json": json.dumps(chunks),
            "sent_chunks": 0,
        }

    async def get_latest_unsent_digest(self, edition_suffix: str | None = None) -> dict[str, Any] | None:
        unsent = [d for d in self.digests.values() if d.get("status") == "SYNTHESIZED"]
        if edition_suffix == "-pm":
            unsent = [
                d for d in unsent
                if str(d["uk_date"]).endswith("-pm") or len(str(d["uk_date"])) == 10
            ]
        elif edition_suffix:
            unsent = [d for d in unsent if str(d["uk_date"]).endswith(edition_suffix)]
        return max(unsent, key=lambda d: d["uk_date"]) if unsent else None

    async def update_digest_progress(self, uk_date: str, sent_chunks: int) -> None:
        self.digests[uk_date]["sent_chunks"] = max(int(self.digests[uk_date].get("sent_chunks") or 0), sent_chunks)

    async def mark_digest_sent(
        self, uk_date: str, sent_at_ms: int, sent_chunks: int | None = None, doc_sent: bool | None = None
    ) -> None:
        self.digests[uk_date]["status"] = "SENT"
        self.digests[uk_date]["telegram_sent_at_ms"] = sent_at_ms
        if sent_chunks is not None:
            self.digests[uk_date]["sent_chunks"] = sent_chunks

    async def has_digest_before(self, before_ms: int) -> bool:
        return any(int(row.get("created_at_ms") or before_ms) < before_ms for row in self.digests.values())

    async def get_weekly_review(self, week_key: str) -> dict[str, Any] | None:
        return self.weekly.get(week_key)

    async def get_latest_unsent_weekly(self) -> dict[str, Any] | None:
        unsent = [w for w in self.weekly.values() if not w.get("telegram_sent_at_ms")]
        return max(unsent, key=lambda w: w["week_key"]) if unsent else None

    async def get_previous_weekly(self, week_key: str) -> dict[str, Any] | None:
        return None

    async def update_weekly_delivery(
        self, week_key: str, *, sent_chunks: int = 0, doc_sent: bool = False, sent_at_ms: int | None = None
    ) -> None:
        self.weekly[week_key]["telegram_sent_at_ms"] = sent_at_ms

    async def save_weekly_review(self, **kwargs: Any) -> None:
        self.weekly[kwargs["week_key"]] = {
            **kwargs,
            "telegram_sent_at_ms": kwargs.get("sent_at_ms"),
        }

    async def list_recent_digests(self, since_uk_date: str, limit: int = 7) -> list[dict[str, Any]]:
        _ = (since_uk_date, limit)
        return list(self.digests.values())

    async def fetch_unassigned_for_digest(
        self, min_score: int, limit_per_topic: int = 25, exclude_source_ids: tuple[str, ...] = (),
        **kwargs: Any,
    ) -> dict[str, list[dict[str, Any]]]:
        _ = (min_score, limit_per_topic, exclude_source_ids, kwargs)
        return {
            "finance": [
                {
                    "id": 10,
                    "title_zh": "英国央行维持利率",
                    "summary_zh": "市场预期明年降息",
                    "key_claims": ["通胀回落"],
                    "stance": "NEUTRAL",
                    "importance_score": 8,
                    "source_type": "rss",
                    "url": "https://example.com/boe",
                    "published_at_ms": 1796550000000,
                }
            ]
        }

    async def fetch_recent_for_weekly(self, since_ms: int, min_score: int = 6, limit: int = 80) -> list[dict[str, Any]]:
        _ = (since_ms, min_score, limit)
        return (await self.fetch_unassigned_for_digest(6))["finance"]


class FakeArchive:
    def __init__(self, root: Path) -> None:
        self.root = root

    def write_daily(self, uk_date: str, content: str) -> Path:
        p = self.root / f"{uk_date}.md"
        p.write_text(content, encoding="utf-8")
        return p

    def write_weekly(self, week_key: str, content: str) -> Path:
        p = self.root / f"{week_key}.md"
        p.write_text(content, encoding="utf-8")
        return p


class FakeTelegram:
    """Minimal Telegram double that records chunks and can fail at chosen indices."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.fail_at: set[int] = set()

    async def send_chunks(
        self,
        chat_id: int,
        chunks: list[str],
        *,
        parse_mode: str | None = "HTML",
        start_at: int = 0,
        on_chunk_sent: Any = None,
    ) -> bool:
        _ = (chat_id, parse_mode)
        for idx in range(start_at, len(chunks)):
            if idx in self.fail_at:
                return False
            self.sent.append(chunks[idx])
            if on_chunk_sent is not None:
                await on_chunk_sent(idx + 1)
        return True

    async def deliver_digest(
        self, chat_id: int, *, chunks: list[str], start_at: int = 0, on_chunk_sent: Any = None, **_: Any
    ) -> bool:
        return await self.send_chunks(chat_id, chunks, start_at=start_at, on_chunk_sent=on_chunk_sent)


class FakeOpsNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str | None]] = []

    async def send(self, message: str, *, severity: str = "WARN", alert_key: str | None = None, **_kw: Any) -> bool:
        self.sent.append((message, severity, alert_key))
        return True


class BotAndSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_telegram_client_html_400_fallback_and_409_conflict(self) -> None:
        sent_bodies: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/getUpdates"):
                return httpx.Response(409, json={"ok": False})
            body = json.loads(request.content.decode("utf-8"))
            sent_bodies.append(body)
            if body.get("parse_mode") == "HTML":
                return httpx.Response(400, json={"ok": False, "description": "can't parse entities"})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

        tg = TelegramClient("123456:SECRET_TOKEN", transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(TelegramConflictError):
                await tg.get_updates()

            ok = await tg.send_message(987654321, "<b>Hello</b> <bad>")
            self.assertTrue(ok)
            self.assertEqual(len(sent_bodies), 2)
            self.assertEqual(sent_bodies[0]["parse_mode"], "HTML")
            self.assertNotIn("parse_mode", sent_bodies[1])
            self.assertEqual(sent_bodies[1]["text"], "Hello ")
        finally:
            await tg.close()

    async def test_an_outage_is_logged_rarely_and_its_end_once(self) -> None:
        down = True

        def handler(_request: httpx.Request) -> httpx.Response:
            if down:
                raise httpx.ConnectError("no route")
            return httpx.Response(200, json={"ok": True, "result": []})

        tg = TelegramClient("123456:SECRET_TOKEN", transport=httpx.MockTransport(handler))
        try:
            with self.assertLogs("src.bot.telegram_client", level="INFO") as logs:
                for _ in range(20):
                    self.assertEqual(await tg.get_updates(), [])
                self.assertEqual((len(logs.output), tg.poll_failures), (5, 20))
                down = False
                await tg.get_updates()
                await tg.get_updates()
            self.assertEqual((len(logs.output), tg.poll_failures), (6, 0))
        finally:
            await tg.close()

    async def test_bot_auth_and_commands(self) -> None:
        sent_texts: list[str] = []

        def tg_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            if request.url.path.endswith("/getMe"):
                return httpx.Response(200, json={"ok": True, "result": {"username": "intel_test_bot"}})
            sent_texts.append(body["text"])
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent_texts)}})

        def llm_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            prompt = body["messages"][1]["content"]
            if "story plan" in prompt:
                payload = {
                    "stories": [
                        {
                            "topic": "finance",
                            "headline_hint": "BOE Hold",
                            "entry_ids": [10],
                            "fact_query": "BOE rate hold",
                            "community_query": "BOE hold debate",
                            "expert_query": "BOE analysis",
                        }
                    ]
                }
            elif "dossier" in prompt:
                payload = {
                    "headline": "BOE Hold",
                    "verified_facts": "Rates held at 4.0%.",
                    "perspectives": "Markets see a slower cut path.",
                    "community_and_experts": "",
                    "key_source_urls": [],
                }
            else:
                payload = {
                    "answer_zh": "NVDA 良率持续改善。",
                    "citations": [
                        {
                            "intel_id": 1,
                            "title_zh": "NVDA 良率追踪",
                            "published_at_uk": "2026-12-06 10:00 GMT",
                            "url": "https://example.com/nvda",
                        }
                    ],
                }
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": json.dumps(payload, ensure_ascii=False)}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 50, "output_tokens": 30},
                },
            )

        with tempfile.TemporaryDirectory() as tmp:
            settings = _make_settings(Path(tmp))
            repos = FakeIntelAndDigestRepos()
            limiter = RateLimiter(repos, max_rpm=60)
            llm = LLMClient(settings, limiter, repos, transport=httpx.MockTransport(llm_handler))
            tg = TelegramClient(settings.TELEGRAM_BOT_TOKEN, transport=httpx.MockTransport(tg_handler))
            collectors = FakeCollectorManager()
            cmds = make_commands(
                collector_manager=collectors,
                query_service=FakeQueryService(repos),
                raw_repo=FakeRawRepo(),
                intel_repo=repos,
                digest_repo=repos,
                rate_limiter=limiter,
                llm_client=llm,
                markdown_archive=FakeArchive(Path(tmp)),
                db=FakeDb(),
                telegram_client=tg,
                settings=settings,
                source_registry=make_registry("hn_frontpage", "rss_broken_sample"),
                now_ms_fn=lambda: int(datetime(2026, 12, 7, 20, 5, tzinfo=UTC).timestamp() * 1000),
            )
            bot = BotHandler(
                telegram_client=tg, commands=cmds, allowed_chat_id=settings.TELEGRAM_CHAT_ID
            )
            try:
                # Unauthorized chat.id or mismatched from.id -> silent drop, zero Telegram POSTs
                ok_unauth1 = await bot.handle_update(
                    {"update_id": 1, "message": {"chat": {"id": 111}, "from": {"id": 111}, "text": "/status"}}
                )
                ok_unauth2 = await bot.handle_update(
                    {
                        "update_id": 2,
                        "message": {"chat": {"id": settings.TELEGRAM_CHAT_ID}, "from": {"id": 111}, "text": "/status"},
                    }
                )
                self.assertFalse(ok_unauth1)
                self.assertFalse(ok_unauth2)
                self.assertEqual(sent_texts, [])

                # Bare URL, /add SSRF, /ask, /entity, /sources, /quota, /status
                await bot.handle_update(
                    {
                        "update_id": 3,
                        "message": {
                            "chat": {"id": settings.TELEGRAM_CHAT_ID},
                            "from": {"id": settings.TELEGRAM_CHAT_ID},
                            "text": "https://example.com/post tech_ai",
                        },
                    }
                )
                self.assertIn("已入库排队蒸馏", sent_texts[-1])
                self.assertIn("&lt;Article&gt;", sent_texts[-1])

                collectors.fail_ssrf = True
                await bot.handle_update(
                    {
                        "update_id": 4,
                        "message": {
                            "chat": {"id": settings.TELEGRAM_CHAT_ID},
                            "from": {"id": settings.TELEGRAM_CHAT_ID},
                            "text": "/add http://127.0.0.1/secret",
                        },
                    }
                )
                self.assertIn("抓取失败", sent_texts[-1])

                for cmd in ("/ask NVDA怎么样", "/entity NVDA 30", "/sources", "/quota", "/status", "/digest run", "/digest finance"):
                    await bot.handle_update(
                        {
                            "update_id": 5,
                            "message": {
                                "chat": {"id": settings.TELEGRAM_CHAT_ID},
                                "from": {"id": settings.TELEGRAM_CHAT_ID},
                                "text": cmd,
                            },
                        }
                    )
                recent = sent_texts[-12:]
                self.assertTrue(any("NVDA 良率持续改善" in text for text in recent))
                self.assertTrue(any("NVDA · 近 30 天时间线" in text for text in recent))
                self.assertTrue(any("启用 2 个" in text for text in recent))
                self.assertTrue(
                    any("HTTP 403 from https://example.org/rss" in text for text in recent)
                )
                self.assertTrue(any("LLM 配额状态" in text for text in recent))
                self.assertTrue(any("排队处理：3 条" in text for text in recent))
                self.assertTrue(any("4 条报道归为 3 件事" in text for text in recent))
                self.assertTrue(any(d.get("status") == "SENT" for d in repos.digests.values()))
                self.assertTrue(
                    any("金融与宏观" in text or "finance" in text for text in sent_texts[-2:])
                )
            finally:
                await llm.close()
                await tg.close()

    async def test_scheduler_uk_jobs_and_idempotency(self) -> None:
        sent_messages: list[str] = []

        def tg_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            if request.url.path.endswith("/getMe"):
                return httpx.Response(200, json={"ok": True, "result": {"username": "intel_test_bot"}})
            sent_messages.append(body["text"])
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent_messages)}})

        def llm_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            prompt = body["messages"][1]["content"]
            if "Weekly Trajectory Review" in prompt:
                payload = {
                    "headline": "周度总结",
                    "trajectories": [],
                    "narrative_shifts": ["Rate cuts"],
                    "recurring_signals": ["BOE"],
                    "source_quality_notes": ["Good"],
                    "summary_markdown": "Weekly details.",
                }
            elif "story plan" in prompt:
                payload = {
                    "stories": [
                        {
                            "topic": "finance",
                            "headline_hint": "BOE Hold",
                            "entry_ids": [10],
                            "fact_query": "BOE rate hold",
                            "community_query": "BOE hold debate",
                            "expert_query": "BOE analysis",
                        }
                    ]
                }
            else:
                payload = {
                    "headline": "BOE Hold",
                    "verified_facts": "Rates held at 4.0%.",
                    "perspectives": "Markets see a slower cut path.",
                    "community_and_experts": "",
                    "key_source_urls": [],
                }
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 80, "output_tokens": 40},
                },
            )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            settings = _make_settings(tmp_path)
            repos = FakeIntelAndDigestRepos()
            limiter = RateLimiter(repos, max_rpm=60)
            llm = LLMClient(settings, limiter, repos, transport=httpx.MockTransport(llm_handler))
            tg = TelegramClient(settings.TELEGRAM_BOT_TOKEN, transport=httpx.MockTransport(tg_handler))
            collectors = FakeCollectorManager()
            db = FakeDb()

            # Sunday 2026-12-06 21:35:00 UTC/GMT (same in UK winter)
            sunday_2135_ms = int(datetime(2026, 12, 6, 21, 35, 0, tzinfo=UTC).timestamp() * 1000)
            mono_now = 100.0
            scheduler = make_scheduler(
                collector_manager=collectors,
                llm_client=llm,
                intel_repo=repos,
                digest_repo=repos,
                markdown_archive=FakeArchive(tmp_path),
                db=db,
                telegram_client=tg,
                ops_notifier=None,
                settings=settings,
                pipeline_config=PipelineConfig(),
                now_ms_fn=lambda: sunday_2135_ms,
                mono_fn=lambda: mono_now,
            )
            try:
                await tick_all(scheduler, sunday_2135_ms)
                self.assertTrue(settings.INTEL_HEARTBEAT_PATH.exists())
                self.assertEqual(len(collectors.collect_calls), 1)
                self.assertEqual(db.maintenance_calls, [90])
                self.assertEqual(repos.digests["2026-12-06-pm"]["status"], "SENT")
                self.assertIsNotNone(repos.weekly["2026-W49"]["telegram_sent_at_ms"])
                sent_after_first = len(sent_messages)
                self.assertGreaterEqual(sent_after_first, 2)

                # Re-running tick in same minute must NOT duplicate digest/weekly/maintenance
                await tick_all(scheduler, sunday_2135_ms + 30_000)
                self.assertEqual(len(sent_messages), sent_after_first)
                self.assertEqual(db.maintenance_calls, [90])

                scheduler.start()
                await scheduler.close()
            finally:
                await llm.close()
                await tg.close()

    async def test_manual_digest_run_waits_for_telegram_success_and_quota_shows_tavily(self) -> None:
        from src.pipeline.web_search import TavilySearchClient

        fail_send = {"value": True}

        def tg_handler(_: httpx.Request) -> httpx.Response:
            if fail_send["value"]:
                return httpx.Response(500, json={"ok": False})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

        def llm_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            prompt = body["messages"][1]["content"]
            if "story plan" in prompt:
                payload = {
                    "stories": [
                        {
                            "topic": "finance",
                            "headline_hint": "BOE",
                            "entry_ids": [10],
                            "fact_query": "BOE rate hold",
                            "community_query": "BOE debate",
                            "expert_query": "BOE analysis",
                        }
                    ]
                }
            else:
                payload = {
                    "headline": "BOE",
                    "verified_facts": "Rates held.",
                    "perspectives": "Cut path slower.",
                    "community_and_experts": "",
                    "key_source_urls": [],
                }
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": json.dumps(payload)}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 20, "output_tokens": 10},
                },
            )

        with tempfile.TemporaryDirectory() as tmp:
            settings = _make_settings(Path(tmp))
            mon_2005_ms = int(datetime(2026, 12, 7, 20, 5, tzinfo=UTC).timestamp() * 1000)
            repos = FakeIntelAndDigestRepos()
            limiter = RateLimiter(repos, max_rpm=60)
            llm = LLMClient(settings, limiter, repos, transport=httpx.MockTransport(llm_handler))
            tg = TelegramClient(settings.TELEGRAM_BOT_TOKEN, transport=httpx.MockTransport(tg_handler))
            web = TavilySearchClient(["tvly-k1", "tvly-k2"], monthly_limit_per_key=1000)
            cmds = make_commands(
                collector_manager=FakeCollectorManager(),
                query_service=FakeQueryService(repos),
                raw_repo=FakeRawRepo(),
                intel_repo=repos,
                digest_repo=repos,
                rate_limiter=limiter,
                llm_client=llm,
                markdown_archive=FakeArchive(Path(tmp)),
                db=FakeDb(),
                web_search=web,
                qa_web_mode="always",
                telegram_client=tg,
                settings=settings,
                now_ms_fn=lambda: mon_2005_ms,
            )
            bot = BotHandler(telegram_client=tg, commands=cmds, allowed_chat_id=settings.TELEGRAM_CHAT_ID)
            try:
                upd = {
                    "update_id": 10,
                    "message": {
                        "chat": {"id": settings.TELEGRAM_CHAT_ID},
                        "from": {"id": settings.TELEGRAM_CHAT_ID},
                        "text": "/digest run",
                    },
                }
                await bot.handle_update(upd)
                # Telegram failed -> digest must remain SYNTHESIZED, NOT SENT
                saved = next(iter(repos.digests.values()))
                self.assertEqual(saved["status"], "SYNTHESIZED")

                # Once Telegram recovers, retry marks SENT
                fail_send["value"] = False
                await bot.handle_update(upd)
                self.assertEqual(saved["status"], "SENT")

                quota_text = (await cmds.dispatch("/quota"))[0]
                self.assertIn("Tavily 联网", quota_text)
                self.assertIn("Key#1 0/1000", quota_text)
                self.assertIn("Key#2 0/1000", quota_text)
            finally:
                await web.close()
                await llm.close()
                await tg.close()

    async def test_scheduler_digest_failure_backoff(self) -> None:
        tg_attempts = {"n": 0}

        def tg_handler(_: httpx.Request) -> httpx.Response:
            tg_attempts["n"] += 1
            return httpx.Response(500, json={"ok": False})

        def llm_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            prompt = body["messages"][1]["content"]
            if "story plan" in prompt:
                payload = {
                    "stories": [
                        {
                            "topic": "finance",
                            "headline_hint": "BOE",
                            "entry_ids": [10],
                            "fact_query": "BOE rate hold",
                            "community_query": "BOE debate",
                            "expert_query": "BOE analysis",
                        }
                    ]
                }
            else:
                payload = {
                    "headline": "BOE",
                    "verified_facts": "Rates held.",
                    "perspectives": "Cut path slower.",
                    "community_and_experts": "",
                    "key_source_urls": [],
                }
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": json.dumps(payload)}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 20, "output_tokens": 10},
                },
            )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            settings = _make_settings(tmp_path)
            repos = FakeIntelAndDigestRepos()
            limiter = RateLimiter(repos, max_rpm=60)
            llm = LLMClient(settings, limiter, repos, transport=httpx.MockTransport(llm_handler))
            tg = TelegramClient(settings.TELEGRAM_BOT_TOKEN, transport=httpx.MockTransport(tg_handler))
            mono = {"t": 100.0}
            mon_2105_ms = int(datetime(2026, 12, 7, 21, 5, 0, tzinfo=UTC).timestamp() * 1000)
            scheduler = make_scheduler(
                collector_manager=FakeCollectorManager(),
                llm_client=llm,
                intel_repo=repos,
                digest_repo=repos,
                markdown_archive=FakeArchive(tmp_path),
                db=FakeDb(),
                telegram_client=tg,
                ops_notifier=None,
                settings=settings,
                pipeline_config=PipelineConfig(),
                now_ms_fn=lambda: mon_2105_ms,
                mono_fn=lambda: mono["t"],
            )
            try:
                await tick_all(scheduler, mon_2105_ms)
                first_attempts = tg_attempts["n"]
                self.assertGreater(first_attempts, 0)

                # 30s later: still inside 300s backoff window -> must NOT hammer Telegram again
                mono["t"] += 30.0
                await tick_all(scheduler, mon_2105_ms + 30_000)
                self.assertEqual(tg_attempts["n"], first_attempts)

                # After 301s: backoff expired -> retries once
                mono["t"] += 280.0
                await tick_all(scheduler, mon_2105_ms + 310_000)
                self.assertGreater(tg_attempts["n"], first_attempts)
            finally:
                await llm.close()
                await tg.close()


    async def test_daily_digest_resumes_partial_send_without_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            settings = _make_settings(tmp_path)
            repos = FakeIntelAndDigestRepos()
            repos.digests["2026-12-06"] = {
                "uk_date": "2026-12-06",
                "status": "SYNTHESIZED",
                "item_count": 3,
                "digest_markdown": "# digest",
                "archive_path": "x.md",
                "telegram_chunks_json": json.dumps(["<b>a</b>", "<b>b</b>", "<b>c</b>"]),
                "sent_chunks": 0,
            }
            tg = FakeTelegram()
            tg.fail_at = {1}
            scheduler = make_scheduler(
                collector_manager=FakeCollectorManager(),
                llm_client=None,
                intel_repo=repos,
                digest_repo=repos,
                markdown_archive=FakeArchive(tmp_path),
                db=FakeDb(),
                telegram_client=tg,
                ops_notifier=None,
                settings=settings,
                pipeline_config=PipelineConfig(),
            )
            fixed_ms = int(datetime(2026, 12, 6, 21, 5, tzinfo=UTC).timestamp() * 1000)
            first = await scheduler._briefings.run_scheduled("pm", now_ms=fixed_ms, uk_date="2026-12-06")
            self.assertFalse(first["telegram_sent"])
            self.assertEqual(tg.sent, ["<b>a</b>"])
            self.assertEqual(repos.digests["2026-12-06"]["sent_chunks"], 1)

            tg.fail_at = set()
            second = await scheduler._briefings.run_scheduled("pm", now_ms=fixed_ms + 60_000, uk_date="2026-12-06")
            self.assertTrue(second["telegram_sent"])
            self.assertEqual(tg.sent, ["<b>a</b>", "<b>b</b>", "<b>c</b>"])
            self.assertEqual(repos.digests["2026-12-06"]["status"], "SENT")

    async def test_cross_midnight_orphan_digest_is_retried(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            settings = _make_settings(tmp_path)
            repos = FakeIntelAndDigestRepos()
            repos.digests["2026-12-07"] = {
                "uk_date": "2026-12-07",
                "status": "SYNTHESIZED",
                "item_count": 1,
                "digest_markdown": "# digest",
                "archive_path": "x.md",
                "telegram_chunks_json": json.dumps(["<b>yesterday</b>"]),
                "sent_chunks": 0,
            }
            tg = FakeTelegram()
            tue_0005_ms = int(datetime(2026, 12, 8, 0, 5, tzinfo=UTC).timestamp() * 1000)
            scheduler = make_scheduler(
                collector_manager=FakeCollectorManager(),
                llm_client=None,
                intel_repo=repos,
                digest_repo=repos,
                markdown_archive=FakeArchive(tmp_path),
                db=FakeDb(),
                telegram_client=tg,
                ops_notifier=None,
                settings=settings,
                pipeline_config=PipelineConfig(),
                now_ms_fn=lambda: tue_0005_ms,
            )
            await tick_all(scheduler, tue_0005_ms)
            self.assertEqual(repos.digests["2026-12-07"]["status"], "SENT")
            self.assertNotIn("2026-12-08", repos.digests)
            self.assertEqual(tg.sent, ["<b>yesterday</b>"])

    async def test_weekly_empty_retries_across_midnight_and_marks_sent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            settings = _make_settings(tmp_path)
            repos = FakeIntelAndDigestRepos()
            repos.weekly["2026-W49"] = {
                "week_key": "2026-W49",
                "item_count": 0,
                "review_markdown": "# weekly",
                "archive_path": "w.md",
                "telegram_sent_at_ms": None,
                "telegram_chunks_json": json.dumps(["<b>quiet week</b>"]),
            }
            tg = FakeTelegram()
            mon_0005_ms = int(datetime(2026, 12, 7, 0, 5, tzinfo=UTC).timestamp() * 1000)
            scheduler = make_scheduler(
                collector_manager=FakeCollectorManager(),
                llm_client=None,
                intel_repo=repos,
                digest_repo=repos,
                markdown_archive=FakeArchive(tmp_path),
                db=FakeDb(),
                telegram_client=tg,
                ops_notifier=None,
                settings=settings,
                pipeline_config=PipelineConfig(),
                now_ms_fn=lambda: mon_0005_ms,
            )
            await tick_all(scheduler, mon_0005_ms)
            self.assertIsNotNone(repos.weekly["2026-W49"]["telegram_sent_at_ms"])
            self.assertEqual(tg.sent, ["<b>quiet week</b>"])

    async def test_quota_degrades_when_tavily_snapshot_fails(self) -> None:
        class BoomWeb:
            enabled = True

            async def get_usage_snapshot(self) -> dict[str, Any]:
                raise RuntimeError("db busy")

        class StubLimiter:
            async def get_quota_snapshot(self) -> dict[str, Any]:
                return {
                    "state": "HEALTHY",
                    "utc_date": "2026-12-06",
                    "uk_date": "2026-12-06",
                    "requests_used": 1,
                    "daily_request_budget": 5000,
                    "general_remaining_requests": 3999,
                    "reserved_remaining_requests": 4999,
                    "tokens_used": 10,
                    "daily_token_budget": 20_000_000,
                    "general_remaining_tokens": 15_999_990,
                    "general_paused": False,
                    "cooldown_remaining_sec": 0,
                }

        cmds = make_commands(
            collector_manager=None,
            query_service=None,
            raw_repo=None,
            intel_repo=None,
            digest_repo=None,
            rate_limiter=StubLimiter(),
            llm_client=None,
            markdown_archive=None,
            db=None,
            web_search=BoomWeb(),
            qa_web_mode="always",
        )
        text = (await cmds.dispatch("/quota"))[0]
        self.assertIn("Tavily 联网：计数暂不可用", text)
        self.assertIn("LLM 配额状态", text)

    async def test_sources_and_entity_are_multi_page_and_unhealthy_first(self) -> None:
        from src.common.time_utils import now_utc_ms

        class BigHealthRepo:
            async def list_health(self) -> list[SourceHealthRecord]:
                records = [
                    SourceHealthRecord(
                        source_id=f"src_{i:02d}",
                        source_type="rss",
                        last_success_at_ms=1_796_550_000_000,
                        items_ingested_total=i,
                    )
                    for i in range(60)
                ]
                records.append(
                    SourceHealthRecord(
                        source_id="src_broken",
                        source_type="rss",
                        consecutive_failures=3,
                        last_error="HTTP 503",
                    )
                )
                records.append(
                    SourceHealthRecord(
                        source_id="src_cool",
                        source_type="youtube",
                        consecutive_failures=1,
                        cooldown_until_ms=now_utc_ms() + 3_600_000,
                    )
                )
                return records

        class ManyEntriesQueryService:
            async def get_entity_timeline(self, canonical_id: str, *, days: int = 30, min_score: int = 1, limit: int = 10):
                _ = (canonical_id, days, min_score, limit)
                return {
                    "canonical_id": "NVDA",
                    "stance_breakdown": {"BULLISH": 30},
                    "entries": [
                        {
                            "title_zh": f"NVDA 深度条目 {i:02d} " + ("长标题填充 " * 20),
                            "url": f"https://example.com/nvda/{i}",
                            "published_at_ms": 1_796_550_000_000 + i,
                            "stance": "BULLISH",
                            "importance_score": 8,
                        }
                        for i in range(30)
                    ],
                }

        cmds = make_commands(
            collector_manager=None,
            query_service=ManyEntriesQueryService(),
            raw_repo=BigHealthRepo(),
            intel_repo=None,
            digest_repo=None,
            rate_limiter=None,
            llm_client=None,
            markdown_archive=None,
            db=None,
            source_registry=make_registry("src_broken", "src_cool", *(f"src_{i:02d}" for i in range(60))),
        )
        overview = await cmds.dispatch_plan("/sources")
        self.assertIn("异常 2 个", overview.chunks[0])
        self.assertEqual([button.label for button in overview.buttons[0]], ["src_broken", "src_cool"])
        pages = await cmds.dispatch("/sources all 7")
        joined = "\n".join(pages)
        self.assertIn("src_broken", joined)
        self.assertIn("src_cool", joined)

        entity_pages = await cmds.dispatch("/entity NVDA 30")
        self.assertGreaterEqual(len(entity_pages), 2)
        entity_joined = "\n".join(entity_pages)
        for i in (0, 29):
            self.assertIn(f"NVDA 深度条目 {i:02d}", entity_joined)

    async def test_scheduler_phase_timeout_propagates_for_ops_alert(self) -> None:
        class SlowCollector:
            async def collect_all(self, *, now_ms: int | None = None) -> dict[str, int]:
                _ = now_ms
                await asyncio.sleep(5)
                return {}

        with tempfile.TemporaryDirectory() as tmp:
            settings = _make_settings(Path(tmp))
            scheduler = make_scheduler(
                collector_manager=SlowCollector(),
                llm_client=None,
                intel_repo=None,
                digest_repo=None,
                markdown_archive=None,
                db=FakeDb(),
                telegram_client=None,
                ops_notifier=None,
                settings=settings,
                pipeline_config=PipelineConfig(),
                now_ms_fn=lambda: 1_796_550_000_000,
            )
            with patch("src.scheduler._COLLECTION_PHASE_TIMEOUT_SEC", 0.01):
                with self.assertRaises(asyncio.TimeoutError):
                    await tick_all(scheduler, 1_796_550_000_000)
            self.assertTrue(settings.INTEL_HEARTBEAT_PATH.exists())

    async def test_scheduler_heartbeats_on_each_phase_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = _make_settings(Path(tmp))
            heartbeats: list[Path] = []
            repos = FakeIntelAndDigestRepos()
            mon_0005_ms = int(datetime(2026, 12, 7, 0, 5, tzinfo=UTC).timestamp() * 1000)
            scheduler = make_scheduler(
                collector_manager=FakeCollectorManager(),
                llm_client=None,
                intel_repo=repos,
                digest_repo=repos,
                markdown_archive=FakeArchive(Path(tmp)),
                db=FakeDb(),
                telegram_client=None,
                ops_notifier=None,
                settings=settings,
                pipeline_config=PipelineConfig(),
                now_ms_fn=lambda: mon_0005_ms,
                write_heartbeat_fn=lambda path: heartbeats.append(path),
            )
            await tick_all(scheduler, mon_0005_ms)
            # Two beats around each of: collection, morning, evening, weekly;
            # maintenance is not due at 00:05.
            self.assertEqual(len(heartbeats), 8)
            self.assertTrue(all(path == settings.INTEL_HEARTBEAT_PATH for path in heartbeats))

    async def test_quota_marks_invalid_tavily_keys(self) -> None:
        class StubLimiter:
            async def get_quota_snapshot(self) -> dict[str, Any]:
                return {
                    "state": "HEALTHY",
                    "utc_date": "2026-12-06",
                    "uk_date": "2026-12-06",
                    "requests_used": 1,
                    "daily_request_budget": 5000,
                    "general_remaining_requests": 3999,
                    "reserved_remaining_requests": 4999,
                    "tokens_used": 10,
                    "daily_token_budget": 20_000_000,
                    "general_remaining_tokens": 15_999_990,
                    "general_paused": False,
                    "cooldown_remaining_sec": 0,
                }

        class InvalidWeb:
            enabled = True

            async def get_usage_snapshot(self) -> dict[str, Any]:
                return {
                    "month": "2026-12",
                    "keys": [
                        {"label": "Key#1", "used": 0, "limit": 1000, "exhausted": False, "invalid": True},
                        {"label": "Key#2", "used": 3, "limit": 1000, "exhausted": False, "invalid": False},
                    ],
                    "total_used": 3,
                    "total_limit": 2000,
                }

        cmds = make_commands(
            collector_manager=None,
            query_service=None,
            raw_repo=None,
            intel_repo=None,
            digest_repo=None,
            rate_limiter=StubLimiter(),
            llm_client=None,
            markdown_archive=None,
            db=None,
            web_search=InvalidWeb(),
            qa_web_mode="always",
        )
        text = (await cmds.dispatch("/quota"))[0]
        self.assertIn("Key#1 0/1000 (无效)", text)
        self.assertNotIn("Key#2 3/1000 (无效)", text)

    async def test_scheduler_alerts_when_brief_fallback_over_half(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = _make_settings(Path(tmp))
            repos = FakeIntelAndDigestRepos()
            repos.digests["2026-12-07-pm"] = {"uk_date": "2026-12-07-pm", "status": "SYNTHESIZED", "sent_chunks": 0}
            ops = FakeOpsNotifier()
            scheduler = make_scheduler(
                collector_manager=FakeCollectorManager(),
                llm_client=None,
                intel_repo=repos,
                digest_repo=repos,
                markdown_archive=FakeArchive(Path(tmp)),
                db=FakeDb(),
                telegram_client=None,
                ops_notifier=ops,
                settings=settings,
                pipeline_config=PipelineConfig(),
                now_ms_fn=lambda: 1_796_550_000_000,
            )
            stats: dict[str, Any] = {"brief_total": 3, "brief_fallback_total": 2}

            async def fake_evening(**kwargs: Any) -> dict[str, Any]:
                return {"status": "empty", "uk_date": "2026-12-07-pm", "telegram_chunks": [],
                        "enrichment_stats": stats}

            with patch("src.briefing_service.run_daily_digest", fake_evening):
                await scheduler._briefings.run_scheduled("pm", now_ms=1_796_550_000_000, uk_date="2026-12-07")
            self.assertEqual(len(ops.sent), 1)
            self.assertIn("2/3", ops.sent[0][0])
            self.assertEqual(ops.sent[0][2], "brief_fallback_2026-12-07-pm")

            stats = {"brief_total": 4, "brief_fallback_total": 1}
            with patch("src.briefing_service.run_daily_digest", fake_evening):
                await scheduler._briefings.run_scheduled("pm", now_ms=1_796_550_000_000, uk_date="2026-12-07")
            self.assertEqual(len(ops.sent), 1)

    async def test_commands_digest_run_alerts_when_brief_fallback_over_half(self) -> None:
        repos = FakeIntelAndDigestRepos()
        repos.digests["2026-12-07-pm"] = {"uk_date": "2026-12-07-pm", "status": "SYNTHESIZED", "sent_chunks": 0}
        ops = FakeOpsNotifier()
        tg = FakeTelegram()
        cmds = make_commands(
            collector_manager=None,
            query_service=FakeQueryService(repos),
            raw_repo=None,
            intel_repo=repos,
            digest_repo=repos,
            rate_limiter=None,
            llm_client=None,
            markdown_archive=None,
            db=None,
            ops_notifier=ops,
            telegram_client=tg,
            now_ms_fn=lambda: int(datetime(2026, 12, 7, 20, 5, tzinfo=UTC).timestamp() * 1000),
        )

        async def fake_evening(**kwargs: Any) -> dict[str, Any]:
            return {"status": "empty", "uk_date": kwargs["uk_date"], "telegram_chunks": ["<b>PM</b>"],
                    "enrichment_stats": {"brief_total": 4, "brief_fallback_total": 3}}

        with patch("src.briefing_service.run_daily_digest", fake_evening):
            chunks = await cmds.dispatch("/digest run pm")
        self.assertEqual(chunks, [])
        self.assertEqual(tg.sent, ["<b>PM</b>"])
        self.assertEqual(len(ops.sent), 1)
        self.assertIn("3/4", ops.sent[0][0])

    async def test_ask_brief_payload_uses_unverified_brief(self) -> None:
        from src.pipeline.briefing_prompts import build_story_deep_ask_prompts

        story = {"story_code": "E7", "topic": "finance", "tier": "brief", "headline": "H",
                 "facts_text": "UNVERIFIED_BRIEF_TEXT", "entry_ids": [1]}
        _, user_no_web = build_story_deep_ask_prompts(story=story, linked_entries=[], question="q?")
        self.assertIn('"tier": "brief"', user_no_web)
        self.assertIn('"unverified_brief": "UNVERIFIED_BRIEF_TEXT"', user_no_web)
        self.assertIn('"verified_facts": ""', user_no_web)
        self.assertNotIn('"verified_facts": "UNVERIFIED_BRIEF_TEXT"', user_no_web)
        self.assertNotIn("补齐核实", user_no_web)

        _, user_web = build_story_deep_ask_prompts(
            story=story, linked_entries=[], question="q?",
            web_results=[{"title": "T", "url": "https://example.com/a", "content": "C"}],
        )
        self.assertIn("补齐核实", user_web)
        self.assertIn("extra_web_results", user_web)

        deep_story = {**story, "tier": "deep", "facts_text": "VERIFIED_TEXT"}
        _, user_deep = build_story_deep_ask_prompts(story=deep_story, linked_entries=[], question="q?")
        self.assertIn('"verified_facts": "VERIFIED_TEXT"', user_deep)
        self.assertNotIn('"unverified_brief"', user_deep)


if __name__ == "__main__":
    unittest.main()
