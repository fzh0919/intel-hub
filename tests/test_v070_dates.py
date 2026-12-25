"""Questions about a period are answered from that period."""

from __future__ import annotations

import asyncio
import tempfile
import threading
import unittest
from datetime import UTC, datetime
from pathlib import Path

from src.common.date_window import find_date_window
from src.pipeline.prompts import build_qa_prompts
from src.storage.db.core import IntelDatabase

# Friday 25 December 2026, noon UTC.
NOW = int(datetime(2026, 12, 25, 12, tzinfo=UTC).timestamp() * 1000)


class DateWindowTest(unittest.TestCase):
    def test_expressions(self) -> None:
        cases = {
            "昨天有什么大事": ("2026-12-24", "2026-12-24"),
            "前天的欧洲央行": ("2026-12-23", "2026-12-23"),
            "today's top AI news": ("2026-12-25", "2026-12-25"),
            "上周英伟达": ("2026-12-14", "2026-12-20"),
            "上上周英伟达": ("2026-12-07", "2026-12-13"),
            "上周五美联储": ("2026-12-18", "2026-12-18"),
            "周三的财报": ("2026-12-23", "2026-12-23"),
            "这个月 AI 发布": ("2026-12-01", "2026-12-31"),
            "上个月选举": ("2026-11-01", "2026-11-30"),
            "过去两周的关税": ("2026-12-12", "2026-12-25"),
            "最近 3 天 OpenAI": ("2026-12-23", "2026-12-25"),
            "2026-12-07 发生了什么": ("2026-12-07", "2026-12-07"),
            "12 月 18 日的央行会议": ("2026-12-18", "2026-12-18"),
            "12月28日发生了什么": ("2025-12-28", "2025-12-28"),
            "12月1日到7日的关税": ("2026-12-01", "2026-12-07"),
            "11月28日至12月3日": ("2026-11-28", "2026-12-03"),
        }
        for text, (first, last) in cases.items():
            with self.subTest(text):
                window, _ = find_date_window(text, NOW)
                assert window is not None
                self.assertEqual((window.first_day.isoformat(), window.last_day.isoformat()), (first, last))

    def test_text_without_a_period(self) -> None:
        for text in ("英伟达最新消息", "今日头条融资", "每周一次的例会", "13月45日", "Python 3.12.1"):
            with self.subTest(text):
                self.assertEqual(find_date_window(text, NOW), (None, text))

    def test_topic_is_left_without_the_period(self) -> None:
        window, topic = find_date_window("昨天英伟达怎么了", NOW)
        assert window is not None
        self.assertEqual((topic, window.label), ("英伟达怎么了", "12 月 24 日"))

    def test_prompt_names_the_period(self) -> None:
        _, user = build_qa_prompts("昨天英伟达怎么了", [], now_ms=NOW)
        self.assertIn("2026-12-24 to 2026-12-24", user)
        _, user = build_qa_prompts("英伟达怎么了", [], now_ms=NOW)
        self.assertNotIn("falls in that period", user)


class ReadThreadTest(unittest.IsolatedAsyncioTestCase):
    async def test_searches_leave_the_event_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = IntelDatabase(Path(tmp) / "hub.db")
            await db.init()
            try:
                names = await asyncio.gather(*(
                    db.run_read(lambda conn: (conn.execute("SELECT 1").fetchone()[0], threading.current_thread().name))
                    for _ in range(4)))
            finally:
                await db.close()
        self.assertTrue(all(value == 1 and name.startswith("intel-hub-read") for value, name in names))


if __name__ == "__main__":
    unittest.main()
