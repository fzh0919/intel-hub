"""Stories continue earlier reports for two weeks and can be read as one line."""

from __future__ import annotations

import unittest
from typing import Any

from src.bot.browse import Browser
from src.engine.query_service import QueryService
from src.pipeline.story_repetition import MAX_MEMORY_ROWS, continue_storyline, load_reported_memory
from src.storage.db.core import IntelDatabase
from src.storage.db.intel_repo import IntelRepo
from src.storage.db.story_repo import StoryRepo


def _row(day: int, code: str, key: str, entity: str) -> dict[str, Any]:
    return {"ref": f"2026-12-{day:02d}-pm:{code}", "headline": f"{key} {day}", "storyline_key": key, "entities": [entity]}


class MemoryRepo:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def build_reported_memory(self, run_keys: list[str]) -> list[dict[str, Any]]:
        return self.rows


CANDIDATES = {"finance": [{"id": 1, "entities": [{"canonical_id": "NVDA", "display_name": "NVIDIA"}]}]}


class MemoryTest(unittest.IsolatedAsyncioTestCase):
    async def test_older_reports_need_a_link_to_today(self) -> None:
        rows = [
            _row(18, "E1", "yesterday", "Anyone"), _row(15, "E1", "chips", "NVIDIA"),
            _row(12, "E2", "chips", "NVIDIA"), _row(11, "E3", "wine", "Bordeaux")]
        memory = await load_reported_memory(MemoryRepo(rows), "2026-12-19", CANDIDATES)
        self.assertEqual([row["ref"][8:] for row in memory], ["18-pm:E1", "15-pm:E1"])

    async def test_size_is_bounded(self) -> None:
        rows = [_row(15, f"E{n}", f"key{n}", "NVIDIA") for n in range(200)]
        self.assertEqual(
            len(await load_reported_memory(MemoryRepo(rows), "2026-12-19", CANDIDATES)), MAX_MEMORY_ROWS)

    def test_key_of_the_earlier_report_is_reused(self) -> None:
        memory = [_row(15, "E1", "chips", "NVIDIA")]
        story = {"headline_hint": "全新标题", "storyline_key": "nvidia-new", "follow_up_of": memory[0]["ref"]}
        self.assertEqual(continue_storyline(story, memory, {})["storyline_key"], "chips")
        self.assertEqual(continue_storyline({**story, "follow_up_of": ""}, memory, {})["storyline_key"], "nvidia-new")


class LineTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.db = IntelDatabase(":memory:")
        await self.db.init()
        self.addAsyncCleanup(self.db.close)
        self.stories = StoryRepo(self.db)
        for number, (day, key, prior) in enumerate((
            ("2026-12-01", "chips", ""), ("2026-12-05", "Chips", ""), ("2026-12-09", "other", "2026-12-05-pm:E1"),
            ("2026-12-10", "wine", ""), ("2026-12-11", "", ""))):
            await self.stories.replace_run_stories(f"{day}-pm", day, "evening", [{
                "story_code": "E1", "topic": "finance", "storyline_key": key, "headline": f"标题 {day}",
                "facts_text": "第一句。第二句。", "follow_up_of": prior}], created_at_ms=number)
        query = QueryService(IntelRepo(self.db), None, None, story_repo=self.stories)  # type: ignore[arg-type]
        self.browser = Browser(query, None)

    async def test_line_follows_keys_and_references(self) -> None:
        for start in ("2026-12-01", "2026-12-09"):
            text = (await self.browser.storyline(f"{start} E1")).chunks[0]
            with self.subTest(start):
                self.assertIn("故事线", text)
                self.assertIn("标题 2026-12-05", text)
        text = (await self.browser.storyline("2026-12-05 E1")).chunks[0]
        self.assertIn("3 次报道", text)
        self.assertLess(text.index("2026-12-01"), text.index("2026-12-09"))
        self.assertNotIn("第二句", text)

    async def test_button_only_when_there_is_a_line(self) -> None:
        with_line = await self.browser.story("2026-12-05 E1")
        without = await self.browser.story("2026-12-11 E1")
        self.assertIn("故事线", [button.label for row in with_line.buttons or [] for button in row])
        self.assertNotIn("故事线", [button.label for row in without.buttons or [] for button in row])
        self.assertIn("只报道过一次", (await self.browser.storyline("2026-12-11 E1")).chunks[0])


if __name__ == "__main__":
    unittest.main()
