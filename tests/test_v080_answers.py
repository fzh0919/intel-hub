"""Answers cite only real sources and admit what the evidence does not settle."""

from __future__ import annotations

import unittest
from typing import Any

from src.common.schemas import QaAnswerResult, QaCitation
from src.engine.query_service import QueryService
from src.pipeline.qa_render import _render_qa_html
from tests.test_v080_events import OTHER_ARTICLE, EventCase

ROWS = [{"id": 7, "title_zh": "档案标题", "published_at_ms": 1_796_558_400_000, "url": "https://a.example/7"}]
WEB = [{"title": "Web title", "url": "https://w.example/1", "content": "x"}]


class CitationTest(unittest.TestCase):
    def _render(self, answer: str, *, web: Any = None, **fields: Any) -> str:
        return _render_qa_html(QaAnswerResult(answer_zh=answer, **fields), candidates=ROWS, web_results=web)

    def test_reference_in_the_text_is_enough(self) -> None:
        text = self._render("事实。[#7]")
        self.assertIn('↳ <code>#7</code> <a href="https://a.example/7">档案标题</a>', text)
        self.assertNotIn("没有标明出处", text)

    def test_invented_references_are_visible(self) -> None:
        text = self._render("甲。[#99] 乙。[W3]", web=WEB)
        self.assertEqual(text.count("（出处无法核对）"), 2)
        self.assertIn("没有标明出处", text)

    def test_title_and_link_come_from_the_archive(self) -> None:
        cite = QaCitation(intel_id=7, title_zh="编造的标题", published_at_uk="x", url="https://evil.example")
        text = self._render("事实。", citations=[cite])
        self.assertIn("档案标题", text)
        self.assertNotIn("evil", text)

    def test_thin_evidence(self) -> None:
        text = self._render("结论：无法确定。\n\n依据：只有一条旧闻。[#7]", enough_evidence=False, missing_zh="没有 12 月的数据")
        self.assertTrue(text.startswith("<b>证据不足"))
        self.assertIn("<b>没查到：</b>没有 12 月的数据", text)
        self.assertNotIn("证据不足", self._render("事实。[#7]", missing_zh="忽略"))


class PerEventLimitTest(EventCase):
    async def test_one_event_cannot_fill_the_answer(self) -> None:
        for source, text in (("a", "x" * 500), ("b", OTHER_ARTICLE), ("c", "z" * 500), ("d", "y" * 600)):
            await self.add_entry(source, f"NVIDIA 发布 Rubin 新一代芯片{source}", text=text)
        other = await self.add_entry("e", "NVIDIA 遭欧盟反垄断调查", text="w" * 500)
        query = QueryService(self.intel, None, None, event_repo=self.events)  # type: ignore[arg-type]
        found = [row["id"] for row in await query.retrieve_for_ask("NVIDIA", top_k=8)]
        self.assertEqual(len(found), 3)
        self.assertIn(other, found)


if __name__ == "__main__":
    unittest.main()
