"""0.9.0: the weekly review has four parts, sources for each line, and answers for last week."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from bs4 import BeautifulSoup

from src.bot.browse import Browser
from src.briefing_service import BriefingService
from src.common.schemas import WeeklyReview
from src.common.time_utils import uk_local_ms
from src.config import PipelineConfig
from src.pipeline.html_options import HtmlOptions
from src.pipeline.weekly_meta import run_weekly_meta
from src.storage.db.core import IntelDatabase
from src.storage.db.digest_repo import DigestRepo
from src.storage.markdown_archive import MarkdownArchive

NOW = uk_local_ms("2026-12-20", 21, 30)
WEEK, NEXT = "2026-W51", "2026-W52"
OPTIONS = HtmlOptions(embed_fonts=False, bot_username="intel_test_bot")


def _story(day: int, code: str, line: str, facts: str) -> dict[str, Any]:
    return {
        "id": day, "created_at_ms": day, "uk_date": f"2026-12-{day}", "run_key": f"2026-12-{day}-pm", "story_code": code,
        "topic": "finance", "headline": f"{line} 第 {day} 日", "storyline_key": line, "facts_text": facts,
        "entry_ids": [], "web_sources": [{"label": "Reuters", "url": f"https://www.reuters.com/{day}"}]}


STORIES = [
    _story(14, "E1", "降息", "央行暗示降息 25 个基点。"), _story(17, "E2", "降息", "央行宣布降息 25 个基点。"),
    _story(15, "E3", "关税", "谈判推迟。"), _story(18, "E1", "芯片", "出口许可获批。")]


def _review(**changes: Any) -> WeeklyReview:
    payload: dict[str, Any] = {
        "headline": "降息落地", "changed": [{"text": "利率下降 25 个基点。", "sources": ["S1"]}, {"text": "没有来源的话。", "sources": []}],
        "threads": [{
            "topic": "finance", "title": "从暗示到降息", "story": "周一放风。\n周四降息 25 个基点。失业率升到 9.9%。",
            "judgement": "明年一月不会再降。", "sources": ["S1", "S3", "S99"]}],
        "checks": [], "outlook": [{"text": "一月会议是否按兵不动", "by": "1 月 28 日"}], **changes}
    return WeeklyReview.model_validate(payload)


class WeeklyCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.db = IntelDatabase(":memory:")
        await self.db.init()
        self.addAsyncCleanup(self.db.close)
        self.repo = DigestRepo(self.db)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.archive = MarkdownArchive(Path(folder.name))
        self.llm = SimpleNamespace(complete_json=AsyncMock(return_value=_review()))
        self.common = {
            "llm_client": self.llm, "digest_repo": self.repo, "markdown_archive": self.archive,
            "intel_repo": SimpleNamespace(fetch_recent_for_weekly=AsyncMock(return_value=[])),
            "story_repo": SimpleNamespace(list_recent_stories=AsyncMock(return_value=STORIES))}

    async def write(self, week: str = WEEK, review: WeeklyReview | None = None) -> dict[str, Any]:
        if review is not None:
            self.llm.complete_json.return_value = review
        return await run_weekly_meta(**self.common, week_key=week, now_ms=NOW, options=OPTIONS)  # type: ignore[arg-type]


class ContentTests(WeeklyCase):
    async def test_four_parts_and_every_line_has_sources(self) -> None:
        res = await self.write()
        text = "\n".join(res["telegram_chunks"])
        parts = [text.index(part) for part in ("本周变了什么", "三条主线", "我上周说错了什么", "下周看什么")]
        self.assertEqual(parts, sorted(parts))
        self.assertEqual(len(res["review"]["threads"]), 3)
        self.assertTrue(all(row["sources"] for row in res["review"]["threads"]))
        self.assertEqual([row["label"] for row in res["review"]["threads"][0]["sources"]], ["12-14 晚 E1", "12-17 晚 E2"])
        self.assertNotIn("没有来源的话", text)

    async def test_invented_numbers_are_removed(self) -> None:
        res = await self.write()
        self.assertIn("降息 25 个基点", res["review_markdown"])
        self.assertNotIn("9.9%", res["review_markdown"])

    async def test_the_page_links_to_the_briefing_and_the_original(self) -> None:
        res = await self.write()
        soup = BeautifulSoup(Path(res["html_archive_path"]).read_text("utf-8"), "html.parser")
        links = [link["href"] for link in soup.select("#story-T1 a")]
        self.assertIn("https://t.me/intel_test_bot?start=2026-12-14-pm_E1", links)
        self.assertIn("https://www.reuters.com/14", links)
        self.assertIn("12-14 至 12-20", soup.select_one(".mast-sub").get_text())


class AccountabilityTests(WeeklyCase):
    async def test_next_week_answers_for_every_statement(self) -> None:
        await self.write()
        res = await self.write(NEXT, _review(checks=[
            {"statement": "P2", "verdict": "wrong", "note": "央行又降了一次。", "sources": ["S4"]},
            {"statement": "P9", "verdict": "right", "sources": ["S1"]}]))
        prompt = self.llm.complete_json.await_args.kwargs["user_prompt"]
        self.assertIn("一月会议是否按兵不动", prompt)
        verdicts = {row["text"]: row["verdict"] for row in res["review"]["checks"]}
        self.assertEqual(verdicts, {"一月会议是否按兵不动": "open", "明年一月不会再降。": "wrong"})
        text = "\n".join(res["telegram_chunks"])
        self.assertIn("说对 0 条，说错 1 条，1 条还没有结果", text)
        self.assertIn("实际：央行又降了一次。", text)

    async def test_a_verdict_without_a_source_stays_open(self) -> None:
        await self.write()
        res = await self.write(NEXT, _review(checks=[{"statement": "P1", "verdict": "right", "sources": []}]))
        self.assertEqual({row["verdict"] for row in res["review"]["checks"]}, {"open"})

    async def test_the_first_review_says_there_is_nothing_to_check(self) -> None:
        res = await self.write()
        self.assertIn("下周开始对账", res["review_markdown"])


class DeliveryTests(WeeklyCase):
    async def test_a_retry_continues_and_does_not_write_again(self) -> None:
        res = await self.write()
        await self.repo.update_weekly_delivery(WEEK, sent_chunks=1)
        await self.repo.update_weekly_delivery(WEEK, doc_sent=True)
        again = await self.write()
        self.assertEqual((again["sent_chunks"], again["telegram_doc_sent"]), (1, True))
        self.assertEqual(again["telegram_chunks"], res["telegram_chunks"])
        self.llm.complete_json.assert_awaited_once()

    async def test_the_service_resumes_and_marks_it_sent(self) -> None:
        await self.write()
        await self.repo.update_weekly_delivery(WEEK, sent_chunks=1)
        tg = SimpleNamespace(deliver_digest=AsyncMock(return_value=True), get_username=AsyncMock(return_value="intel_test_bot"))
        service = BriefingService(
            llm_client=self.llm, intel_repo=None, digest_repo=self.repo, markdown_archive=self.archive, telegram_client=tg,
            ops_notifier=None, settings=SimpleNamespace(TELEGRAM_CHAT_ID=1, INTEL_FONTS_DIR=None),  # type: ignore[arg-type]
            pipeline_config=PipelineConfig(), now_ms_fn=lambda: NOW)
        await service.run_weekly(week_key=WEEK)
        self.assertEqual(tg.deliver_digest.await_args.kwargs["start_at"], 1)
        saved = await self.repo.get_weekly_review(WEEK)
        assert saved is not None
        self.assertEqual(saved["telegram_sent_at_ms"], NOW)

    async def test_weekly_command_shows_the_stored_review_with_buttons(self) -> None:
        res = await self.write()
        plan = await Browser(None, self.repo).weekly()
        self.assertEqual(plan.chunks, res["telegram_chunks"])
        self.assertEqual(plan.html_path, res["html_archive_path"])
        self.assertEqual(plan.buttons[0][0].command, "/story 2026-12-14 E1")
        self.assertTrue(json.loads((await self.repo.get_latest_weekly() or {})["review_json"])["threads"])


if __name__ == "__main__":
    unittest.main()
