"""0.9.0: /status speaks plainly, failed items have a way out, usage details do not grow forever."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from src.bot.status_report import StatusReport
from src.briefing_service import BriefingService
from src.common.time_utils import now_utc_ms, uk_local_ms
from src.config import PipelineConfig
from src.storage.db.core import IntelDatabase
from src.storage.db.digest_repo import DigestRepo
from src.storage.db.raw_repo import RawRepo

DAY = 86_400_000


def _quota(state: str = "HEALTHY") -> dict[str, Any]:
    return {
        "state": state, "requests_used": 10, "daily_request_budget": 100, "tokens_used": 340,
        "daily_token_budget": 1000, "cooldown_remaining_sec": 12.0}


class StatusCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.db = IntelDatabase(":memory:")
        await self.db.init()
        self.addAsyncCleanup(self.db.close)
        self.raw = RawRepo(self.db)

    def report(self, quota: dict[str, Any], latest: dict[str, Any] | None, broken: tuple[str, ...] = ()) -> StatusReport:
        health = [SimpleNamespace(source_id=name, consecutive_failures=5) for name in broken]
        raw = SimpleNamespace(
            count_by_status=self.raw.count_by_status, requeue_failed=self.raw.requeue_failed,
            dismiss_failed=self.raw.dismiss_failed, list_health=AsyncMock(return_value=health))
        sources = [SimpleNamespace(config=SimpleNamespace(source_id=name, enabled=True)) for name in broken]
        return StatusReport(
            raw_repo=raw, digest_repo=None, rate_limiter=SimpleNamespace(get_quota_snapshot=AsyncMock(return_value=quota)),
            query_service=SimpleNamespace(
                get_latest_digest=AsyncMock(return_value=latest), merge_stats=AsyncMock(return_value={})),
            db=self.db, web_search=None, web_mode="auto", briefings=None,
            source_registry=SimpleNamespace(list_all=lambda: sources))  # type: ignore[arg-type]

    async def failed_item(self, number: int, *, scored: bool) -> None:
        raw_id = await self.raw.insert_raw(
            source_type="rss", source_id="s", url=f"https://a.com/{number}", title="t", raw_text="x" * 60,
            published_at_ms=1, ingested_at_ms=1)
        if scored:
            await self.raw.mark_triaged(raw_id, keep=True, score=8, topic="finance", reason="", triaged_at_ms=1)
        for _ in range(3):
            await self.raw.record_prompt_failure(raw_id, "bad json")

    async def test_all_well(self) -> None:
        latest = {"uk_date": "2026-12-24-pm", "status": "SENT", "telegram_sent_at_ms": uk_local_ms("2026-12-24", 20, 3)}
        text = (await self.report(_quota(), latest).status()).chunks[0]
        self.assertTrue(text.startswith("<b>一切正常</b>"))
        self.assertIn("12-24 晚报", text)
        self.assertIn("用了 34%", text)

    async def test_problems_come_first_and_say_what_to_do(self) -> None:
        latest = {"uk_date": "2026-12-24-pm", "status": "SYNTHESIZED"}
        text = (await self.report(_quota("BUDGET_EXHAUSTED"), latest, ("rss_a",)).status()).chunks[0]
        self.assertTrue(text.startswith("<b>有 3 处需要留意</b>"))
        for expected in ("UTC 零点后恢复", "系统会自动重试", "rss_a 连续失败"):
            self.assertIn(expected, text)

    async def test_failed_items_can_be_retried_or_dismissed(self) -> None:
        await self.failed_item(1, scored=False)
        await self.failed_item(2, scored=True)
        report = self.report(_quota(), None)
        plan = await report.status()
        self.assertIn("2 条内容多次处理失败", plan.chunks[0])
        self.assertIn("已重新排队 2 条", (await report.status(plan.buttons[0][0].command.split()[1])).chunks[0])
        counts = await self.raw.count_by_status()
        self.assertEqual((counts["PENDING"], counts["TRIAGED"], counts["FAILED"]), (1, 1, 0))
        await self.failed_item(3, scored=False)
        self.assertIn("已忽略 1 条", (await report.status("skip")).chunks[0])

    async def test_old_usage_is_summarized_without_changing_totals(self) -> None:
        digests, now = DigestRepo(self.db), now_utc_ms()
        for age, success in ((100, True), (100, False), (1, True)):
            await digests.log_llm_usage(
                stage="triage", model_name="m", prompt_tokens=10, cached_tokens=0, output_tokens=5, latency_ms=1,
                success=success, created_at_ms=now - age * DAY, uk_date=f"d{age}", error_code=None)
        for _ in range(2):
            await self.db.maintenance(now_ms=now)
        async with self.db.read_conn() as conn:
            daily = [tuple(row) for row in conn.execute(
                "SELECT calls, failures, prompt_tokens, output_tokens FROM llm_usage_daily")]
            left = conn.execute("SELECT COUNT(*) FROM llm_usage_logs").fetchone()[0]
        self.assertEqual((daily, left), ([(2, 1, 20, 10)], 1))


class NextIssueTest(unittest.TestCase):
    def test_next_issue(self) -> None:
        service = BriefingService(
            llm_client=None, intel_repo=None, digest_repo=None, markdown_archive=None, telegram_client=None,
            ops_notifier=None, settings=None, pipeline_config=PipelineConfig())  # type: ignore[arg-type]
        for clock, expected in (((6, 0), ("am", 25, 7)), ((7, 15), ("pm", 25, 20)), ((21, 0), ("am", 26, 7))):
            edition, due_ms = service.next_issue(uk_local_ms("2026-12-25", *clock))
            minute = 15 if edition == "am" else 0
            self.assertEqual((edition, due_ms), (expected[0], uk_local_ms(f"2026-12-{expected[1]}", expected[2], minute)))


if __name__ == "__main__":
    unittest.main()
