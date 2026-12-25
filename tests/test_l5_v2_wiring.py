"""Offline v0.2.0 wiring tests for scheduler, bot commands, and app composition (L5)."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from src.bot.commands import BotCommands
from src.common.schemas import CollectedItem, QaAnswerResult
from src.config import AppConfig, EnvSettings, PipelineConfig
from src.main import IntelHubApp
from src.briefing_service import SYNTHESIS_TIMEOUT_SEC
from src.scheduler import Scheduler
from src.storage.db.story_repo import StoryRepo
from tests.helpers import make_commands, make_scheduler, tick_all

MON_0715_MS = int(datetime(2026, 12, 7, 7, 15, tzinfo=UTC).timestamp() * 1000)
MON_2005_MS = int(datetime(2026, 12, 7, 20, 5, tzinfo=UTC).timestamp() * 1000)
SUN_2130_MS = int(datetime(2026, 12, 6, 21, 30, tzinfo=UTC).timestamp() * 1000)


def _settings(tmp_path: Path) -> EnvSettings:
    return EnvSettings(
        LLM_API_KEY="sk-test-valid-key-1234567890",
        LLM_BASE_URL="https://llm.example.com/v1",
        LLM_MODEL="test-model",
        TELEGRAM_BOT_TOKEN="123456:ABCDEF_valid_bot_token",
        TELEGRAM_CHAT_ID=987654321,
        INTEL_INGEST_TOKEN="i" * 36,
        INTEL_READ_TOKEN="r" * 36,
        INTEL_API_HOST="127.0.0.1",
        INTEL_HEARTBEAT_PATH=tmp_path / "intel_hub.heartbeat",
        INTEL_DB_PATH=tmp_path / "intel.db",
        INTEL_ARCHIVE_DIR=tmp_path / "archives",
    )


class FakeDigestRepo:
    def __init__(
        self,
        digests: dict[str, dict[str, Any]] | None = None,
        weekly: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.digests = {key: dict(value) for key, value in (digests or {}).items()}
        self.weekly = {key: dict(value) for key, value in (weekly or {}).items()}

    async def get_digest(self, uk_date: str | None = None) -> dict[str, Any] | None:
        if uk_date is not None:
            return self.digests.get(uk_date)
        rows = [row for row in self.digests.values() if row.get("status") != "FAILED"]
        return max(rows, key=lambda row: str(row["uk_date"]), default=None)

    async def get_latest_unsent_digest(self, edition_suffix: str | None = None) -> dict[str, Any] | None:
        rows = [row for row in self.digests.values() if row.get("status") == "SYNTHESIZED"]
        if edition_suffix == "-pm":
            rows = [row for row in rows if str(row["uk_date"]).endswith("-pm") or len(str(row["uk_date"])) == 10]
        elif edition_suffix:
            rows = [row for row in rows if str(row["uk_date"]).endswith(edition_suffix)]
        return max(rows, key=lambda row: str(row["uk_date"]), default=None)

    async def update_digest_progress(self, uk_date: str, sent_chunks: int) -> None:
        row = self.digests.setdefault(uk_date, {"uk_date": uk_date, "status": "SYNTHESIZED"})
        row["sent_chunks"] = max(int(row.get("sent_chunks") or 0), sent_chunks)

    async def mark_digest_sent(
        self, uk_date: str, sent_at_ms: int, sent_chunks: int | None = None, doc_sent: bool | None = None
    ) -> None:
        row = self.digests.setdefault(uk_date, {"uk_date": uk_date, "status": "SYNTHESIZED"})
        row["status"] = "SENT"
        row["telegram_sent_at_ms"] = sent_at_ms
        if sent_chunks is not None:
            row["sent_chunks"] = sent_chunks

    async def mark_digest_failed(self, uk_date: str) -> None:
        self.digests.setdefault(uk_date, {"uk_date": uk_date})["status"] = "FAILED"

    async def list_recent_digests(self, since_uk_date: str, limit: int = 7) -> list[dict[str, Any]]:
        rows = [row for row in self.digests.values() if str(row["uk_date"]) >= since_uk_date]
        return sorted(rows, key=lambda row: str(row["uk_date"]), reverse=True)[:limit]

    async def has_digest_before(self, before_ms: int) -> bool:
        return any(int(row.get("created_at_ms") or before_ms) < before_ms for row in self.digests.values())

    async def get_weekly_review(self, week_key: str) -> dict[str, Any] | None:
        return self.weekly.get(week_key)

    async def get_latest_unsent_weekly(self) -> dict[str, Any] | None:
        rows = [row for row in self.weekly.values() if not row.get("telegram_sent_at_ms")]
        return max(rows, key=lambda row: str(row["week_key"]), default=None)

    async def get_previous_weekly(self, week_key: str) -> dict[str, Any] | None:
        return None

    async def update_weekly_delivery(
        self, week_key: str, *, sent_chunks: int = 0, doc_sent: bool = False, sent_at_ms: int | None = None
    ) -> None:
        self.weekly.setdefault(week_key, {})["telegram_sent_at_ms"] = sent_at_ms

    async def save_weekly_review(self, **kwargs: Any) -> None:
        self.weekly[str(kwargs["week_key"])] = {**kwargs, "telegram_sent_at_ms": kwargs.get("sent_at_ms")}


class FakeCollectorManager:
    def __init__(self) -> None:
        self.add_calls: list[tuple[str, str]] = []

    async def collect_all(self, *, now_ms: int | None = None) -> dict[str, int]:
        _ = now_ms
        return {"sources_checked": 0, "created": 0, "duplicate": 0, "failed": 0, "cooldown": 0}

    async def fetch_and_ingest_url(
        self, raw_url: str, *, topic_hint: str = "general", source_id: str = "telegram_adhoc", now_ms: int | None = None
    ) -> tuple[CollectedItem, tuple[str, int, str | None]]:
        _ = (source_id, now_ms)
        self.add_calls.append((raw_url, topic_hint))
        item = CollectedItem(
            source_type="url",
            source_id="telegram_adhoc",
            url=raw_url,
            title="Wiring Article",
            topic_hint=topic_hint,  # type: ignore[arg-type]
            published_at_ms=1_796_550_000_000,
            raw_text="Body " * 20,
        )
        return item, ("created", 42, None)


class FakeDb:
    async def backup(self, day: str) -> None:
        _ = day

    async def maintenance(self, *, retention_days: int = 90) -> dict[str, int]:
        _ = retention_days
        return {"pruned_rows": 0}

    async def db_size_bytes(self) -> int:
        return 0


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[str] = []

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
            self.sent.append(chunks[idx])
            if on_chunk_sent is not None:
                await on_chunk_sent(idx + 1)
        return True

    async def deliver_digest(
        self, chat_id: int, *, chunks: list[str], start_at: int = 0, on_chunk_sent: Any = None, **_: Any
    ) -> bool:
        return await self.send_chunks(chat_id, chunks, start_at=start_at, on_chunk_sent=on_chunk_sent)


class EmptyStoryRepo:
    async def list_stories_for_run(self, run_key: str) -> list[dict[str, Any]]:
        _ = run_key
        return []


class FakeQueryService:
    def __init__(self, digest_repo: FakeDigestRepo) -> None:
        self._digest_repo = digest_repo
        self.story_calls: list[tuple[str, str | None]] = []

    async def get_latest_digest(self, uk_date: str | None = None) -> dict[str, Any] | None:
        return await self._digest_repo.get_digest(uk_date)

    async def list_issue_stories(self, run_key: str) -> list[dict[str, Any]]:
        _ = run_key
        return []

    async def get_story_for_deep_ask(self, story_code: str, *, uk_date: str | None = None) -> dict[str, Any]:
        self.story_calls.append((story_code, uk_date))
        entry = {
            "id": 11,
            "title_zh": "欧盟关税原文",
            "summary_zh": "欧盟委员会宣布调查结论。",
            "raw_text": "linked raw text",
            "published_at_ms": 1_796_550_000_000,
            "url": "https://news.example.com/11",
        }
        return {
            "id": 1,
            "story_code": "E1",
            "topic": "politics",
            "headline": "欧盟对中国电动车加征关税",
            "facts_text": "委员会称基于补贴调查。",
            "perspectives_text": "中方称将反制。",
            "community_text": "",
            "entry_ids": [11],
            "linked_entries": [entry],
        }


class FakeLLM:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def complete_json(self, **kwargs: Any) -> QaAnswerResult:
        self.calls.append(kwargs)
        return QaAnswerResult(answer_zh="STORY_ANSWER E1 深度回答", citations=[])


class FakeOps:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, message: str, **kwargs: Any) -> bool:
        self.sent.append({"message": message, **kwargs})
        return True


class FakeRateLimiter:
    async def get_quota_snapshot(self) -> dict[str, Any]:
        return {
            "reserved_remaining_requests": 50,
            "reserved_remaining_tokens": 100_000,
            "cooldown_remaining_sec": 0,
        }


def _scheduler(
    tmp_path: Path,
    repo: FakeDigestRepo,
    *,
    tg: Any,
    story_repo: Any,
    web_search: Any,
    heartbeat_calls: list[Path],
    ops: Any = None,
    config: PipelineConfig | None = None,
) -> Scheduler:
    def _heartbeat(path: Path) -> None:
        heartbeat_calls.append(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("ok", encoding="utf-8")

    return make_scheduler(
        collector_manager=FakeCollectorManager(),
        llm_client=None,
        intel_repo=repo,
        digest_repo=repo,
        markdown_archive=None,
        db=FakeDb(),
        telegram_client=tg,
        ops_notifier=ops,
        settings=_settings(tmp_path),
        pipeline_config=config or PipelineConfig(),
        story_repo=story_repo,
        web_search=web_search,
        now_ms_fn=lambda: MON_0715_MS,
        write_heartbeat_fn=_heartbeat,
    )


class SchedulerWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_0715_tick_synthesizes_and_marks_morning_sent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = FakeDigestRepo()
            heartbeats: list[Path] = []
            morning_calls: list[dict[str, Any]] = []
            evening_calls: list[dict[str, Any]] = []
            weekly_calls: list[dict[str, Any]] = []
            story_sentinel = EmptyStoryRepo()
            web_sentinel = object()

            async def fake_morning(**kwargs: Any) -> dict[str, Any]:
                morning_calls.append(kwargs)
                key = f"{kwargs['uk_date']}-am"
                chunks = ["<b>morning</b>"]
                repo.digests[key] = {"uk_date": key, "status": "SYNTHESIZED", "sent_chunks": 0}
                return {"status": "synthesized", "uk_date": key, "telegram_chunks": chunks, "sent_chunks": 0}

            async def fake_evening(**kwargs: Any) -> dict[str, Any]:
                evening_calls.append(kwargs)
                return {"status": "empty", "uk_date": f"{kwargs['uk_date']}-pm", "telegram_chunks": []}

            async def fake_weekly(**kwargs: Any) -> dict[str, Any]:
                weekly_calls.append(kwargs)
                return {"status": "empty", "week_key": "2026-W50", "telegram_chunks": []}

            scheduler = _scheduler(
                tmp_path, repo, tg=None, story_repo=story_sentinel, web_search=web_sentinel, heartbeat_calls=heartbeats
            )
            with (
                patch("src.briefing_service.run_morning_brief", fake_morning),
                patch("src.briefing_service.run_daily_digest", fake_evening),
                patch("src.briefing_service.run_weekly_meta", fake_weekly),
            ):
                await tick_all(scheduler, MON_0715_MS)

            self.assertEqual(len(morning_calls), 1)
            kwargs = morning_calls[0]
            self.assertEqual(kwargs["uk_date"], "2026-12-07")
            self.assertIs(kwargs["story_repo"], story_sentinel)
            self.assertIs(kwargs["web_search"], web_sentinel)
            self.assertEqual(kwargs["window_hours"], 16)
            self.assertEqual(kwargs["tavily_budget"], 6)
            self.assertEqual(kwargs["max_total_stories"], 16)
            self.assertTrue(callable(kwargs["on_progress"]))
            before = len(heartbeats)
            kwargs["on_progress"]()
            self.assertGreater(len(heartbeats), before)
            self.assertEqual(repo.digests["2026-12-07-am"]["status"], "SENT")
            self.assertEqual(evening_calls, [])
            self.assertEqual(weekly_calls, [])
            self.assertTrue((tmp_path / "intel_hub.heartbeat").exists())

    async def test_2005_skips_new_morning_but_runs_evening_with_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = FakeDigestRepo()
            heartbeats: list[Path] = []
            morning_calls: list[dict[str, Any]] = []
            evening_calls: list[dict[str, Any]] = []
            progress_writes: list[tuple[int, int]] = []

            async def fake_morning(**kwargs: Any) -> dict[str, Any]:
                morning_calls.append(kwargs)
                return {"status": "empty", "uk_date": "x", "telegram_chunks": []}

            async def fake_evening(**kwargs: Any) -> dict[str, Any]:
                evening_calls.append(kwargs)
                before = len(heartbeats)
                kwargs["on_progress"]()
                progress_writes.append((before, len(heartbeats)))
                key = f"{kwargs['uk_date']}-pm"
                repo.digests[key] = {"uk_date": key, "status": "SYNTHESIZED", "sent_chunks": 0}
                return {"status": "synthesized", "uk_date": key, "telegram_chunks": ["<b>evening</b>"], "sent_chunks": 0}

            async def fake_weekly(**kwargs: Any) -> dict[str, Any]:
                _ = kwargs
                return {"status": "empty", "week_key": "2026-W50", "telegram_chunks": []}

            scheduler = _scheduler(
                tmp_path, repo, tg=None, story_repo=EmptyStoryRepo(), web_search=object(), heartbeat_calls=heartbeats
            )
            with (
                patch("src.briefing_service.run_morning_brief", fake_morning),
                patch("src.briefing_service.run_daily_digest", fake_evening),
                patch("src.briefing_service.run_weekly_meta", fake_weekly),
            ):
                await tick_all(scheduler, MON_2005_MS)

            self.assertEqual(morning_calls, [])
            self.assertEqual(len(evening_calls), 1)
            self.assertEqual(evening_calls[0]["uk_date"], "2026-12-07")
            self.assertEqual(evening_calls[0]["brief_max_per_topic"], 3)
            self.assertEqual(evening_calls[0]["deep_max_total"], 10)
            self.assertEqual(evening_calls[0]["source_soft_cap"], 4)
            self.assertEqual(evening_calls[0]["candidate_max_age_hours"], 72)
            self.assertEqual(evening_calls[0]["min_per_topic"], 0)
            self.assertTrue(callable(evening_calls[0]["on_progress"]))
            self.assertGreater(progress_writes[0][1], progress_writes[0][0])
            self.assertEqual(repo.digests["2026-12-07-pm"]["status"], "SENT")
            self.assertTrue((tmp_path / "intel_hub.heartbeat").exists())

    async def test_pending_morning_is_resumed_after_2000(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = FakeDigestRepo(
                {
                    "2026-12-07-am": {
                        "uk_date": "2026-12-07-am",
                        "status": "SYNTHESIZED",
                        "digest_markdown": "# morning",
                        "sent_chunks": 0,
                    }
                }
            )
            heartbeats: list[Path] = []
            morning_calls: list[dict[str, Any]] = []
            tg = FakeTelegram()

            async def fake_morning(**kwargs: Any) -> dict[str, Any]:
                morning_calls.append(kwargs)
                return {
                    "status": "synthesized_pending_send",
                    "uk_date": "2026-12-07-am",
                    "telegram_chunks": ["<b>resume-morning</b>"],
                    "sent_chunks": 0,
                }

            async def fake_evening(**kwargs: Any) -> dict[str, Any]:
                return {"status": "empty", "uk_date": f"{kwargs['uk_date']}-pm", "telegram_chunks": []}

            async def fake_weekly(**kwargs: Any) -> dict[str, Any]:
                _ = kwargs
                return {"status": "empty", "week_key": "2026-W50", "telegram_chunks": []}

            scheduler = _scheduler(
                tmp_path, repo, tg=tg, story_repo=EmptyStoryRepo(), web_search=object(), heartbeat_calls=heartbeats
            )
            with (
                patch("src.briefing_service.run_morning_brief", fake_morning),
                patch("src.briefing_service.run_daily_digest", fake_evening),
                patch("src.briefing_service.run_weekly_meta", fake_weekly),
            ):
                await tick_all(scheduler, MON_2005_MS)

            self.assertEqual(len(morning_calls), 1)
            self.assertEqual(morning_calls[0]["uk_date"], "2026-12-07-am")
            self.assertIn("<b>resume-morning</b>", tg.sent)
            self.assertEqual(repo.digests["2026-12-07-am"]["status"], "SENT")

    async def test_sunday_2130_runs_weekly_meta_with_story_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = FakeDigestRepo()
            heartbeats: list[Path] = []
            weekly_calls: list[dict[str, Any]] = []
            story_sentinel = EmptyStoryRepo()

            async def fake_morning(**kwargs: Any) -> dict[str, Any]:
                _ = kwargs
                return {"status": "empty", "uk_date": "x", "telegram_chunks": []}

            async def fake_evening(**kwargs: Any) -> dict[str, Any]:
                return {"status": "empty", "uk_date": f"{kwargs['uk_date']}-pm", "telegram_chunks": []}

            async def fake_weekly(**kwargs: Any) -> dict[str, Any]:
                weekly_calls.append(kwargs)
                return {
                    "status": "synthesized",
                    "week_key": "2026-W49",
                    "item_count": 1,
                    "review_markdown": "# weekly",
                    "archive_path": "weekly.md",
                    "telegram_chunks": ["<b>weekly</b>"],
                }

            scheduler = _scheduler(
                tmp_path, repo, tg=None, story_repo=story_sentinel, web_search=object(), heartbeat_calls=heartbeats
            )
            with (
                patch("src.briefing_service.run_morning_brief", fake_morning),
                patch("src.briefing_service.run_daily_digest", fake_evening),
                patch("src.briefing_service.run_weekly_meta", fake_weekly),
            ):
                await tick_all(scheduler, SUN_2130_MS)

            self.assertEqual(len(weekly_calls), 1)
            self.assertIs(weekly_calls[0]["story_repo"], story_sentinel)
            self.assertIsNotNone(repo.weekly["2026-W49"]["telegram_sent_at_ms"])


    async def test_morning_degraded_topics_send_warn_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = FakeDigestRepo()
            heartbeats: list[Path] = []
            ops = FakeOps()

            async def fake_morning(**kwargs: Any) -> dict[str, Any]:
                key = f"{kwargs['uk_date']}-am"
                repo.digests[key] = {"uk_date": key, "status": "SYNTHESIZED", "sent_chunks": 0}
                return {
                    "status": "synthesized", "uk_date": key, "telegram_chunks": ["<b>morning</b>"],
                    "sent_chunks": 0, "degraded_topics": ["finance"],
                }

            async def fake_evening(**kwargs: Any) -> dict[str, Any]:
                return {"status": "empty", "uk_date": f"{kwargs['uk_date']}-pm", "telegram_chunks": []}

            async def fake_weekly(**kwargs: Any) -> dict[str, Any]:
                _ = kwargs
                return {"status": "empty", "week_key": "2026-W50", "telegram_chunks": []}

            scheduler = _scheduler(
                tmp_path, repo, tg=None, story_repo=EmptyStoryRepo(), web_search=object(),
                heartbeat_calls=heartbeats, ops=ops,
            )
            with (
                patch("src.briefing_service.run_morning_brief", fake_morning),
                patch("src.briefing_service.run_daily_digest", fake_evening),
                patch("src.briefing_service.run_weekly_meta", fake_weekly),
            ):
                await tick_all(scheduler, MON_0715_MS)

            warns = [row for row in ops.sent if row.get("severity") == "WARN"]
            self.assertTrue(any("finance" in row["message"] for row in warns))

    async def test_morning_planner_fallback_alerts_and_passes_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = FakeDigestRepo()
            heartbeats: list[Path] = []
            ops = FakeOps()
            morning_calls: list[dict[str, Any]] = []
            config = PipelineConfig(morning_max_total_stories=12, evening_candidate_max_age_hours=48)

            async def fake_morning(**kwargs: Any) -> dict[str, Any]:
                morning_calls.append(kwargs)
                key = f"{kwargs['uk_date']}-am"
                repo.digests[key] = {"uk_date": key, "status": "SYNTHESIZED", "sent_chunks": 0}
                return {
                    "status": "synthesized", "uk_date": key, "telegram_chunks": ["<b>morning</b>"],
                    "sent_chunks": 0, "planner_fallback": True,
                }

            async def fake_evening(**kwargs: Any) -> dict[str, Any]:
                return {"status": "empty", "uk_date": f"{kwargs['uk_date']}-pm", "telegram_chunks": []}

            async def fake_weekly(**kwargs: Any) -> dict[str, Any]:
                _ = kwargs
                return {"status": "empty", "week_key": "2026-W50", "telegram_chunks": []}

            scheduler = _scheduler(
                tmp_path, repo, tg=None, story_repo=EmptyStoryRepo(), web_search=object(),
                heartbeat_calls=heartbeats, ops=ops, config=config,
            )
            with (
                patch("src.briefing_service.run_morning_brief", fake_morning),
                patch("src.briefing_service.run_daily_digest", fake_evening),
                patch("src.briefing_service.run_weekly_meta", fake_weekly),
            ):
                await tick_all(scheduler, MON_0715_MS)

            self.assertEqual(morning_calls[0]["max_total_stories"], 12)
            fallback_alerts = [
                row for row in ops.sent if row.get("alert_key") == "morning_plan_fallback_2026-12-07-am"
            ]
            self.assertEqual(len(fallback_alerts), 1)
            self.assertEqual(fallback_alerts[0]["severity"], "WARN")

    async def test_synthesis_phase_timeout_and_keepalive(self) -> None:
        self.assertEqual(SYNTHESIS_TIMEOUT_SEC, 900.0)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            heartbeats: list[Path] = []
            scheduler = _scheduler(
                tmp_path, FakeDigestRepo(), tg=None, story_repo=EmptyStoryRepo(),
                web_search=object(), heartbeat_calls=heartbeats,
            )

            async def slow() -> str:
                await asyncio.sleep(0.12)
                return "ok"

            with patch("src.scheduler._HEARTBEAT_KEEPALIVE_SEC", 0.01):
                result = await scheduler._run_phase("briefing", slow(), 5.0)

            self.assertEqual(result, "ok")
            self.assertGreaterEqual(len(heartbeats), 3)


class BotWiringTests(unittest.IsolatedAsyncioTestCase):
    def _commands(
        self,
        repo: FakeDigestRepo,
        *,
        collector: FakeCollectorManager | None = None,
        query_service: Any | None = None,
        pipeline_config: PipelineConfig | None = None,
        story_repo: Any = None,
        ops: Any = None,
        tg: Any = None,
        now_ms: int = MON_2005_MS,
    ) -> BotCommands:
        return make_commands(
            collector_manager=collector or FakeCollectorManager(),
            query_service=query_service or FakeQueryService(repo),
            raw_repo=None,
            intel_repo=repo,
            digest_repo=repo,
            rate_limiter=FakeRateLimiter(),
            llm_client=FakeLLM(),
            markdown_archive=None,
            db=FakeDb(),
            story_repo=story_repo,
            pipeline_config=pipeline_config,
            ops_notifier=ops,
            telegram_client=tg,
            now_ms_fn=lambda: now_ms,
        )

    async def test_digest_run_am_and_pm_dispatch_morning_and_evening(self) -> None:
        repo = FakeDigestRepo()
        story_sentinel = EmptyStoryRepo()
        config = PipelineConfig(
            morning_window_hours=14,
            morning_tavily_budget=5,
            evening_tavily_budget=40,
            evening_stories_per_topic_min=2,
            evening_stories_per_topic_max=4,
            evening_max_total_stories=10,
            evening_brief_per_topic_max=5,
            evening_deep_max_total=9,
            evening_source_soft_cap=2,
            evening_concurrency=2,
        )
        am, pm = FakeTelegram(), FakeTelegram()
        morning = self._commands(repo, pipeline_config=config, story_repo=story_sentinel, tg=am, now_ms=MON_0715_MS)
        evening = self._commands(repo, pipeline_config=config, story_repo=story_sentinel, tg=pm)
        morning_calls: list[dict[str, Any]] = []
        evening_calls: list[dict[str, Any]] = []

        async def fake_morning(**kwargs: Any) -> dict[str, Any]:
            morning_calls.append(kwargs)
            return {"status": "empty", "uk_date": f"{kwargs['uk_date']}-am", "telegram_chunks": ["<b>AM</b>"]}

        async def fake_evening(**kwargs: Any) -> dict[str, Any]:
            evening_calls.append(kwargs)
            return {"status": "empty", "uk_date": f"{kwargs['uk_date']}-pm", "telegram_chunks": ["<b>PM</b>"]}

        with (
            patch("src.briefing_service.run_morning_brief", fake_morning),
            patch("src.briefing_service.run_daily_digest", fake_evening),
        ):
            self.assertEqual(await morning.dispatch("/digest run am"), [])
            self.assertEqual(await evening.dispatch("/digest run pm"), [])

        self.assertEqual(am.sent, ["<b>AM</b>"])
        self.assertEqual(pm.sent, ["<b>PM</b>"])
        self.assertIs(morning_calls[0]["story_repo"], story_sentinel)
        self.assertEqual(morning_calls[0]["window_hours"], 14)
        self.assertEqual(morning_calls[0]["tavily_budget"], 5)
        self.assertIs(evening_calls[0]["story_repo"], story_sentinel)
        self.assertEqual(evening_calls[0]["tavily_budget"], 40)
        self.assertEqual(evening_calls[0]["max_per_topic"], 4)
        self.assertEqual(evening_calls[0]["max_total_stories"], 10)
        self.assertEqual(evening_calls[0]["brief_max_per_topic"], 5)
        self.assertEqual(evening_calls[0]["deep_max_total"], 9)
        self.assertEqual(evening_calls[0]["source_soft_cap"], 2)
        self.assertEqual(evening_calls[0]["concurrency"], 2)
        self.assertEqual(morning_calls[0]["max_total_stories"], 16)
        self.assertEqual(evening_calls[0]["candidate_max_age_hours"], 72)
        self.assertEqual(evening_calls[0]["min_per_topic"], 2)

    async def test_digest_run_am_planner_fallback_sends_warn_and_config(self) -> None:
        repo = FakeDigestRepo()
        ops = FakeOps()
        config = PipelineConfig(
            morning_max_total_stories=13, morning_source_soft_cap=3, evening_candidate_max_age_hours=48)
        morning = self._commands(repo, pipeline_config=config, ops=ops, now_ms=MON_0715_MS)
        evening = self._commands(repo, pipeline_config=config, ops=ops)
        morning_calls: list[dict[str, Any]] = []
        evening_calls: list[dict[str, Any]] = []

        async def fake_morning(**kwargs: Any) -> dict[str, Any]:
            morning_calls.append(kwargs)
            return {
                "status": "empty", "uk_date": f"{kwargs['uk_date']}-am",
                "telegram_chunks": ["<b>AM</b>"], "planner_fallback": True,
            }

        async def fake_evening(**kwargs: Any) -> dict[str, Any]:
            evening_calls.append(kwargs)
            return {"status": "empty", "uk_date": f"{kwargs['uk_date']}-pm", "telegram_chunks": ["<b>PM</b>"]}

        with (
            patch("src.briefing_service.run_morning_brief", fake_morning),
            patch("src.briefing_service.run_daily_digest", fake_evening),
        ):
            await morning.dispatch("/digest run am")
            await evening.dispatch("/digest run pm")

        self.assertEqual(morning_calls[0]["max_total_stories"], 13)
        self.assertEqual(morning_calls[0]["source_soft_cap"], 3)
        self.assertEqual(evening_calls[0]["candidate_max_age_hours"], 48)
        fallback_alerts = [
            row for row in ops.sent
            if str(row.get("alert_key") or "").startswith("morning_plan_fallback_")
        ]
        self.assertEqual(len(fallback_alerts), 1)
        self.assertEqual(fallback_alerts[0]["severity"], "WARN")

    async def test_digest_am_and_pm_render_only_their_edition(self) -> None:
        repo = FakeDigestRepo(
            {
                "2026-12-06-am": {
                    "uk_date": "2026-12-06-am",
                    "status": "SENT",
                    "digest_markdown": "# 早报\n\n早报专属内容",
                },
                "2026-12-07-pm": {
                    "uk_date": "2026-12-07-pm",
                    "status": "SENT",
                    "digest_markdown": "# 晚报\n\n晚报专属内容",
                },
            }
        )
        commands = self._commands(repo)
        with patch("src.bot.commands.now_utc_ms", return_value=MON_2005_MS):
            am_text = "\n".join(await commands.dispatch("/digest am"))
            pm_text = "\n".join(await commands.dispatch("/digest pm"))
        self.assertIn("早报专属内容", am_text)
        self.assertNotIn("晚报专属内容", am_text)
        self.assertIn("晚报专属内容", pm_text)
        self.assertNotIn("早报专属内容", pm_text)

    async def test_ask_story_code_and_add_politics_and_help_topics(self) -> None:
        repo = FakeDigestRepo()
        collector = FakeCollectorManager()
        query_service = FakeQueryService(repo)
        commands = self._commands(repo, collector=collector, query_service=query_service)

        answer = (await commands.dispatch("/ask E1 为什么会这样"))[0]
        self.assertIn("STORY_ANSWER", answer)
        self.assertEqual(query_service.story_calls, [("E1", None)])

        added = (await commands.dispatch("/add https://example.com/x politics"))[0]
        self.assertEqual(collector.add_calls, [("https://example.com/x", "politics")])
        self.assertIn("politics", added)

        help_text = (await commands.dispatch("/help"))[0]
        for token in ("/today", "/find", "/weekly", "/sources", "12-18 晚 E6", "/digest am|pm"):
            self.assertIn(token, help_text)


class AppCompositionTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_wires_story_repo_and_reverse_close_releases_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app = IntelHubApp(_settings(tmp_path), AppConfig(sources=[]), no_bot=True, api_port_override=0)
            with patch.object(app.scheduler, "start") as scheduler_start:
                await app.start()
                scheduler_start.assert_called_once()
                self.assertIsInstance(app.story_repo, StoryRepo)
                self.assertIs(app.query_service.story_repo, app.story_repo)
                self.assertIs(app.briefings._story_repo, app.story_repo)
                self.assertIs(app.briefings._web_search, app.web_search)
                self.assertIsNotNone(app.db._write_conn)
                await app.close()
            self.assertIsNone(app.db._write_conn)


if __name__ == "__main__":
    unittest.main()
