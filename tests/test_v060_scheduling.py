"""Regression tests for independent scheduling, catch-up runs, previews and the concurrent bot."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx

from src.bot.commands import CommandPlan
from src.bot.handlers import BotHandler
from src.bot.telegram_client import TelegramClient
from src.briefing_preview import PreviewDigestRepo
from src.config import PipelineConfig
from src.healthcheck import check_heartbeat
from src.liveness import Liveness
from src.scheduler import Scheduler
from src.storage.db.core import IntelDatabase
from src.storage.db.state_repo import StateRepo
from tests.helpers import make_commands


def _ms(day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(2026, 12, day, hour, minute, tzinfo=UTC).timestamp() * 1000)


class FakeRepo:
    def __init__(self, first_digest_ms: int | None = 0) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.first_digest_ms = first_digest_ms
        self.reviews: dict[str, dict[str, Any]] = {}

    async def get_latest_unsent_digest(self, suffix: str | None = None) -> dict[str, Any] | None:
        _ = suffix
        return None

    async def get_digest(self, uk_date: str) -> dict[str, Any] | None:
        return self.rows.get(uk_date)

    async def has_digest_before(self, before_ms: int) -> bool:
        return self.first_digest_ms is not None and self.first_digest_ms < before_ms

    async def get_latest_unsent_weekly(self) -> None:
        return None

    async def get_weekly_review(self, week_key: str) -> dict[str, Any] | None:
        return self.reviews.get(week_key)


class FakeBriefings:
    def __init__(self, repo: FakeRepo) -> None:
        self.repo = repo
        self.editions: list[tuple[str, str]] = []
        self.weeks: list[str] = []

    def is_due(self, edition: str, ts_ms: int) -> bool:
        hour = datetime.fromtimestamp(ts_ms / 1000, UTC).hour
        return hour >= 20 if edition == "pm" else 8 <= hour < 20

    async def run_scheduled(self, edition: str, *, now_ms: int, uk_date: str) -> dict[str, Any]:
        _ = now_ms
        self.editions.append((edition, uk_date))
        self.repo.rows[f"{uk_date}-{edition}"] = {"status": "SENT"}
        return {"status": "synthesized", "uk_date": f"{uk_date}-{edition}", "telegram_sent": True}

    async def run_weekly(self, *, now_ms: int, week_key: str) -> dict[str, Any]:
        _ = now_ms
        self.weeks.append(week_key)
        self.repo.reviews[week_key] = {"telegram_sent_at_ms": 1}
        return {"status": "synthesized", "telegram_sent": True}


def _scheduler(repo: FakeRepo, collector: Any = None, **kwargs: Any) -> tuple[Scheduler, FakeBriefings]:
    briefings = FakeBriefings(repo)
    return Scheduler(
        briefings=briefings,  # type: ignore[arg-type]
        collector_manager=collector or SimpleNamespace(collect_all=AsyncMock(return_value={})),
        digest_repo=repo,
        db=SimpleNamespace(maintenance=AsyncMock(), backup=AsyncMock()),
        ops_notifier=None,
        settings=SimpleNamespace(RAW_TEXT_RETENTION_DAYS=90, secret_values=lambda: ()),  # type: ignore[arg-type]
        pipeline_config=PipelineConfig(),
        beat_fn=lambda _name: None,
        **kwargs,
    ), briefings


class SchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def test_hanging_collection_does_not_block_the_morning_brief(self) -> None:
        async def _hang(**_: Any) -> None:
            await asyncio.sleep(60)

        now = _ms(9, 8, 30)
        scheduler, briefings = _scheduler(
            FakeRepo(), SimpleNamespace(collect_all=_hang), now_ms_fn=lambda: now, tick_seconds=0.01)
        scheduler.start()
        try:
            for _ in range(200):
                if briefings.editions:
                    break
                await asyncio.sleep(0.01)
        finally:
            with patch("src.scheduler.asyncio.wait", new=AsyncMock(return_value=(set(), set(scheduler._tasks)))):
                await scheduler.close()
        self.assertIn(("am", "2026-12-09"), briefings.editions)

    async def test_failed_sweep_waits_for_its_next_turn(self) -> None:
        collect = AsyncMock(side_effect=RuntimeError("down"))
        clock = [1000.0]
        scheduler, _ = _scheduler(
            FakeRepo(), SimpleNamespace(collect_all=collect), mono_fn=lambda: clock[0])
        with self.assertRaises(RuntimeError):
            await scheduler.run_collection_tick(_ms(9, 10))
        clock[0] += 30
        await scheduler.run_collection_tick(_ms(9, 10))
        self.assertEqual(collect.await_count, 1)

    async def test_missed_evening_is_caught_up_before_the_morning_brief(self) -> None:
        scheduler, briefings = _scheduler(FakeRepo())
        await scheduler.run_briefing_tick(_ms(9, 3))
        await scheduler.run_briefing_tick(_ms(9, 3, 1))
        self.assertEqual(briefings.editions, [("pm", "2026-12-08")])

    async def test_missed_evening_is_skipped_once_the_morning_brief_is_due_or_on_a_new_install(self) -> None:
        late, late_runs = _scheduler(FakeRepo())
        await late.run_briefing_tick(_ms(9, 9))
        self.assertNotIn(("pm", "2026-12-08"), late_runs.editions)
        fresh, fresh_runs = _scheduler(FakeRepo(first_digest_ms=None))
        await fresh.run_briefing_tick(_ms(9, 3))
        self.assertEqual(fresh_runs.editions, [])

    async def test_missed_weekly_review_is_caught_up_within_two_days(self) -> None:
        # 2026-12-13 is a Sunday, the default review day.
        soon, soon_runs = _scheduler(FakeRepo())
        await soon.run_briefing_tick(_ms(14, 9))
        self.assertEqual(soon_runs.weeks, ["2026-W50"])
        late, late_runs = _scheduler(FakeRepo())
        await late.run_briefing_tick(_ms(16, 9))
        self.assertEqual(late_runs.weeks, [])


class LivenessTests(unittest.TestCase):
    def test_one_silent_component_fails_the_check_even_while_others_beat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path, clock = Path(tmp) / "hb", [time.time() - 1000]
            liveness = Liveness(path, now_fn=lambda: clock[0])
            liveness.register("bot", max_silence_sec=180)
            liveness.register("worker", max_silence_sec=1800)
            clock[0] += 1000
            liveness.beat("worker")
            self.assertFalse(check_heartbeat(path)[0])
            liveness.beat("bot")
            self.assertTrue(check_heartbeat(path)[0])


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_afternoon_manual_run_leaves_the_official_evening_issue_free(self) -> None:
        repo, tg, used = FakeRepo(), AsyncMock(), []

        async def _digest(**kwargs: Any) -> dict[str, Any]:
            used.append(kwargs["digest_repo"])
            return {"status": "synthesized", "uk_date": f"{kwargs['uk_date']}-pm", "telegram_chunks": ["正文"]}

        clock = [_ms(9, 15)]
        commands = make_commands(
            collector_manager=None, query_service=None, raw_repo=None, rate_limiter=None, db=None,
            digest_repo=repo, telegram_client=tg, now_ms_fn=lambda: clock[0])
        repo.mark_digest_sent = AsyncMock()  # type: ignore[attr-defined]
        with patch("src.briefing_service.run_daily_digest", _digest):
            await commands.dispatch("/digest run pm")
            self.assertIsInstance(used[0], PreviewDigestRepo)
            repo.mark_digest_sent.assert_not_awaited()  # type: ignore[attr-defined]
            self.assertIn("预览", tg.deliver_digest.await_args.kwargs["chunks"][0])
            clock[0] = _ms(9, 20, 5)
            await commands.dispatch("/digest run pm")
        self.assertIs(used[1], repo)
        repo.mark_digest_sent.assert_awaited_once()  # type: ignore[attr-defined]


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.deleted: list[int] = []

    async def deliver_digest(self, chat_id: int, *, chunks: list[str], **_: Any) -> bool:
        self.sent += chunks
        return True

    async def send_message(self, chat_id: int, text: str, **_: Any) -> bool:
        self.sent.append(text)
        return True

    async def send_status(self, chat_id: int, text: str) -> int:
        self.sent.append(text)
        return 77

    async def send_typing(self, chat_id: int) -> None:
        return None

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        self.deleted.append(message_id)


class FakeCommands:
    def __init__(self) -> None:
        self.release = asyncio.Event()

    @staticmethod
    def is_slow(text: str) -> bool:
        return text.startswith("/ask")

    async def dispatch_plan(self, text: str, context: Any = None) -> CommandPlan:
        if self.is_slow(text):
            await self.release.wait()
        return CommandPlan([f"answer {text}"])


def _update(uid: int, text: str) -> dict[str, Any]:
    return {"update_id": uid, "message": {"chat": {"id": 42}, "from": {"id": 42}, "text": text}}


async def _wait_until(condition: Callable[[], bool], timeout: float = 2.0) -> None:
    """Poll until the condition holds or time runs out; the caller's assertions report a failure."""
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)


class ConcurrentBotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tg, self.commands = FakeTelegram(), FakeCommands()
        self.bot = BotHandler(
            telegram_client=self.tg, commands=self.commands, allowed_chat_id=42)  # type: ignore[arg-type]

    async def test_status_answers_while_a_question_is_still_running(self) -> None:
        with patch("src.bot.handlers._ACK_AFTER_SEC", 0.0):
            await self.bot._accept_update(_update(1, "/ask x"))
            await self.bot._accept_update(_update(2, "/status"))
            await _wait_until(lambda: "answer /status" in self.tg.sent
                              and any("正在处理" in text for text in self.tg.sent))
            self.assertIn("answer /status", self.tg.sent)
            self.assertTrue(any("正在处理" in text for text in self.tg.sent))
            self.assertNotIn("answer /ask x", self.tg.sent)
            self.commands.release.set()
            await asyncio.gather(*self.bot._slow_tasks)
        self.assertEqual(self.tg.sent[-1], "answer /ask x")
        self.assertEqual(self.tg.deleted, [77])

    async def test_cancel_stops_the_running_question(self) -> None:
        await self.bot._accept_update(_update(1, "/ask x"))
        await asyncio.sleep(0)
        await self.bot._accept_update(_update(2, "/cancel"))
        await _wait_until(lambda: bool(self.tg.sent) and not self.bot._slow_tasks)
        self.assertEqual(self.tg.sent, ["已停止 1 个请求。"])
        self.assertFalse(self.bot._slow_tasks)

    async def test_restart_does_not_repeat_a_handled_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = IntelDatabase(Path(tmp) / "x.db")
            await db.init()
            state = StateRepo(db)
            first = BotHandler(telegram_client=self.tg, commands=self.commands,  # type: ignore[arg-type]
                               allowed_chat_id=42, state=state)
            await first._load_offset()
            self.assertTrue(await first._claim(_update(10, "/ask x")))
            second = BotHandler(telegram_client=self.tg, commands=self.commands,  # type: ignore[arg-type]
                                allowed_chat_id=42, state=state)
            await second._load_offset()
            self.assertEqual(second._offset, 11)
            self.assertFalse(await second._claim(_update(10, "/ask x")))
            await db.close()


class RateLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_429_waits_as_told_and_a_failed_chunk_stops_the_rest(self) -> None:
        replies = [
            httpx.Response(429, json={"parameters": {"retry_after": 7}}),
            httpx.Response(200, json={"ok": True}),
            httpx.Response(500, json={"ok": False}),
        ]
        bodies: list[bytes] = []

        def _handler(req: httpx.Request) -> httpx.Response:
            bodies.append(req.content)
            return replies.pop(0) if replies else httpx.Response(200, json={"ok": True})

        sleep = AsyncMock()
        tg = TelegramClient("tok", transport=httpx.MockTransport(_handler), sleep_fn=sleep)
        try:
            self.assertFalse(await tg.send_message(42, "\n\n".join(c * 3000 for c in "abcd"), parse_mode=None))
        finally:
            await tg.close()
        sleep.assert_awaited_once_with(7.0)
        self.assertEqual(len(bodies), 3)
