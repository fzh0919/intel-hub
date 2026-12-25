"""Numbers are traced to their sources, stories say how well they are sourced, and quiet days are allowed."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from src.common.numbers import find_quantities, source_quantities, unsupported
from src.common.schemas import EveningSelectionPlan
from src.pipeline.digest_synthesizer import run_daily_digest
from src.pipeline.evidence import NUMBER_NOTE, evidence_labels, review_story, supported_text
from src.pipeline.telegram_index import render_concise_telegram_chunks
from tests.test_l4_digests_v2 import NOW_MS, FakeArchive, FakeDigestRepo, FakeIntelRepo, FakeStoryRepo, ScriptedLLM, _entry


class NumberTest(unittest.TestCase):
    def _missing(self, claim: str, source: str) -> list[float]:
        return [quantity.value for quantity in unsupported(claim, source_quantities([source]))]

    def test_same_number_in_another_notation(self) -> None:
        for claim, source in (
            ("营收 3.5 亿美元，增长 12%", "revenue of $347.8 million, up 12 percent"),
            ("降息 0.5 个百分点", "cut rates by 50 basis points"),
            ("裁员 1.2 万人", "cut 12,000 jobs"),
            ("造成 45 人死亡", "killed forty-five people"),
            ("超 30 亿美元", "worth $3.2bn"),
            ("增长 20-30%", "between 20 and 30 percent"),
            ("约 33% 的员工", "a third of staff"),
            ("达 1500 亿元", "规模达一千五百亿元"),
            ("市值 3 万亿美元", "a $3T company"),
        ):
            with self.subTest(claim):
                self.assertEqual(self._missing(claim, source), [])

    def test_wrong_numbers(self) -> None:
        self.assertEqual(self._missing("营收 35 亿美元", "revenue of $350 million"), [3.5e9])
        self.assertEqual(self._missing("造成 45 人死亡", "killed 54 people"), [45])
        self.assertEqual(self._missing("上涨 5%", "shares rose 8% to $5"), [5])

    def test_english_spellings_in_sources(self) -> None:
        for claim, sources in (
            ("降息 25 个基点", ("a 25-basis-point cut", "a quarter-point cut", "a quarter of a percentage point",
                            "a quarter-percentage-point cut", "a twenty-five-basis-point cut")),
            ("加息 50 个基点", ("half a percentage point", "a half-point rise", "a 50\u2011basis\u2011point rise")),
            ("加息 75 个基点", ("a three-quarter-point rise", "three quarters of a percentage point")),
            ("领先 12 个百分点", ("leads by 12 points", "a 12-point lead", "a 12-percentage-point lead")),
            ("高 6 个百分点", ("six points above", "6 points above")),
            ("约 24 名", ("about two dozen",)),
            ("约 36 名", ("three dozen", "3 dozen")),
            ("约 12 名", ("a dozen",)),
            ("20 世纪 60 年代", ("the 1960s",)),
            ("20世纪90年代以来", ("since the 1990s",)),
            ("50 万", ("half a million", "a half-million people")),
            ("25 万", ("a quarter of a million", "a quarter million")),
            ("75 万", ("three quarters of a million",)),
            ("1 万亿美元", ("a trillion dollars", "a trillion-dollar company")),
            ("10 亿", ("a billion",)),
            ("5 亿", ("half a billion",)),
            ("10 万", ("a hundred thousand",)),
            ("150 万", ("one and a half million", "one-and-a-half million people")),
            ("125 万", ("one and a quarter million",)),
            ("50 万", ("five hundred thousand",)),
            ("250 万", ("two million five hundred thousand", "2 and a half million")),
            ("120 名", ("one hundred and twenty", "a hundred and twenty people")),
            ("350 名", ("three hundred fifty",)),
            ("1250 名", ("one thousand, two hundred and fifty", "one thousand two hundred fifty")),
            ("2.5%", ("two and a half percent", "two-and-a-half per cent", "two and a half percentage points")),
            ("125 个基点", ("one hundred and twenty-five basis points", "one and a quarter points")),
            ("70%", ("seven in ten", "7 in 10", "seven-in-10")),
            ("75%", ("three out of four",)),
            ("20%", ("one in five", "a fifth of staff", "fell by a fifth.", "one-fifth")),
            ("40%", ("two-fifths",)),
            ("10%", ("a tenth of output", "one in ten")),
            ("增长 30%", ("up 30pc", "up 30 pct", "up 30-percent")),
            ("增长 20-30%", ("by 20-30pc",)),
            ("增长 5%", ("up 5pc", "up 5 pct")),
            ("500 名", ("cut 500 - BP said",)),
        ):
            for source in sources:
                with self.subTest(claim=claim, source=source):
                    self.assertEqual(self._missing(claim, source), [])

    def test_lookalike_english_supports_nothing(self) -> None:
        for claim, sources in (
            ("降息 25 个基点", ("sales in the last quarter", "first quarter results", "the quarter's point of sale",
                            "one and a quarter points", "a 25-member board")),
            ("加息 50 个基点", ("in the first half", "one and a half percentage points")),
            ("增长 12%", ("a 12-point plan", "the index hit 1,012 points", "12 PCs", "12 PC makers")),
            ("增长 20%", ("20 bpd", "20 PCs", "for a fifth straight month", "its fifth plant")),
            ("增长 10%", ("its tenth anniversary", "a tenth consecutive rise", "seven in 10,000")),
            ("增长 300%", ("the Dow rose 300 points", "the Dow rose three hundred points")),
            ("70%", ("seven in 2026", "ten in seven")),
            ("约 24 名", ("a dozen", "two people", "dozens")),
            ("30 名", ("ten and twenty", "ten, twenty")),
            ("111 名", ("one hundred, eleven", "hundreds of eleven")),
            ("250 万", ("two million, half of them", "two and a half thousand")),
            ("50 万", ("one and a half million", "a million", "half the staff")),
            ("1 万亿美元", ("a billion dollars", "trillions")),
        ):
            for source in sources:
                with self.subTest(claim=claim, source=source):
                    self.assertNotEqual(self._missing(claim, source), [])

    def test_cheng_is_a_unit_only_when_it_stands_alone(self) -> None:
        for claim in ("欧盟 27 成员国", "12 成功案例", "15 成立于此", "20 成为首选", "30 成本项", "二十七成员国"):
            with self.subTest(claim):
                self.assertEqual([q.value for q in find_quantities(claim) if q.is_percent], [])
        for claim in ("增长 3 成", "增长 3 成左右", "3 成交易", "3 成员工", "3 成人员", "3 成本地企业", "3 成年轻人", "3 成分别来自"):
            with self.subTest(claim):
                self.assertEqual(self._missing(claim, "up 30%"), [])
                self.assertEqual(self._missing(claim, "up 40%"), [30])
        self.assertEqual(self._missing("增长 30%", "增长三成"), [])
        self.assertEqual(self._missing("增长 30%", "三成员国"), [30])

    def test_dates_names_and_small_counts_are_not_checked(self) -> None:
        self.assertEqual(self._missing("2026 年 12 月 25 日 08:30，GPT-5 和 H100，第 12 轮，3 家，12-26 起", "x"), [])


ROWS: dict[int, dict[str, Any]] = {
    1: {"id": 1, "url": "https://www.wire.example/a", "raw_text": "The deal is worth $350 million.", "title_zh": "交易达成"},
    2: {"id": 2, "url": "https://news.paper.co.uk/b", "raw_text": "Both sides signed on Monday in Paris."},
    3: {"id": 3, "url": "https://portal.example/c", "raw_text": "Copied.", "reprint_of": 1},
    4: {"id": 4, "url": "https://news.ycombinator.com/item?id=1", "raw_text": "Thread", "source_type": "hn"},
}


class ReviewTest(unittest.IsolatedAsyncioTestCase):
    async def _review(self, facts: str, ids: list[int], **extra: Any) -> dict[str, Any]:
        options = {key: extra.pop(key) for key in ("web", "degraded", "context") if key in extra}
        story = {"headline": "标题", "facts_text": facts, "entry_ids": ids, **extra}
        await review_story(story, keys=("facts_text",), entries_by_id=ROWS, **options)
        return story

    async def test_unsupported_sentence_is_removed(self) -> None:
        story = await self._review("交易额 3.5 亿美元。溢价达 40%。双方周一签约。", [1, 2])
        self.assertEqual(story["facts_text"], "交易额 3.5 亿美元。双方周一签约。")
        self.assertEqual(story["enrichment_stats"]["evidence"]["removed"], 1)

    async def test_only_the_aside_is_removed(self) -> None:
        story = await self._review("交易额 3.5 亿美元（约合 3.2 亿欧元）。", [1])
        self.assertEqual(story["facts_text"], "交易额 3.5 亿美元。")

    async def test_single_sentence_is_kept_and_marked(self) -> None:
        story = await self._review("溢价达 40%。", [1])
        self.assertEqual(story["facts_text"], f"溢价达 40%。{NUMBER_NOTE}")

    async def test_headline_and_figures(self) -> None:
        blocks = {"key_figures": [{"num": "3.5", "unit": "亿美元", "label": "a"}, {"num": "40%", "label": "b"}],
                  "deck": "交易溢价 40%。", "timeline": None}
        story = await self._review("双方签约。", [1], visual_blocks=blocks)
        self.assertEqual((story["visual_blocks"]["key_figures"], story["visual_blocks"]["deck"]), ([], ""))
        story = {"headline": "溢价 40% 成交", "facts_text": "双方签约。", "entry_ids": [1]}
        await review_story(story, keys=("facts_text",), entries_by_id=ROWS)
        self.assertEqual(story["headline"], "交易达成")

    async def test_levels(self) -> None:
        for ids, expected in (([1, 2], "多源印证（2 家）"), ([1, 3, 4], "单一来源"), ([4], "仅社区讨论")):
            with self.subTest(ids):
                self.assertEqual(evidence_labels(await self._review("双方签约。", ids))[0], expected)
        self.assertEqual(evidence_labels(await self._review("双方签约。", [1, 2], degraded=True))[0], "未复核")
        self.assertEqual(evidence_labels({}), ("", ""))

    async def test_web_page_counts_only_when_it_confirms_a_number(self) -> None:
        web = {"facts_web": [
            {"url": "https://other.example/x", "content": "Unrelated 77 things"},
            {"url": "https://agency.example/y", "content": "a $350m deal"}]}
        story = await self._review("交易额 3.5 亿美元。", [1], web=web)
        self.assertEqual(story["enrichment_stats"]["evidence"]["publishers"], ["wire.example", "agency.example"])

    def test_overview_has_no_numbers_of_its_own(self) -> None:
        self.assertEqual(supported_text("降息 25 基点。涨 9%。", ["降息 25 个基点"]), "降息 25 基点。")
        self.assertEqual(supported_text("涨 9%。", ["无"]), "")


class QuickReadTest(unittest.TestCase):
    def test_three_leads_with_their_evidence(self) -> None:
        stories = [
            {"story_code": f"E{n}", "topic": "finance", "headline": f"标题{n}", "facts_text": f"第一句{n}。第二句。",
             "entry_ids": [n], "tier": "deep", "enrichment_stats": {"evidence": {"level": "single"}}} for n in range(1, 6)]
        scores = {n: {"importance_score": n} for n in range(1, 6)}
        text = render_concise_telegram_chunks(
            edition="evening", target_date="2026-12-07", stories=stories, entries_by_id=scores)[0]
        quick = text.split("【", 1)[0]
        self.assertIn("1. <b>标题5</b> <code>[E5]</code>\n第一句5。 <i>单一来源</i>", quick)
        self.assertEqual(quick.count("第一句"), 3)
        self.assertNotIn("第二句", quick)


class QuietEveningTest(unittest.IsolatedAsyncioTestCase):
    async def test_reason_is_sent_instead_of_filler(self) -> None:
        llm = ScriptedLLM({"digest_select": EveningSelectionPlan(stories=[], quiet_reason="都是昨天事件的重复报道。")})
        repo = FakeDigestRepo()
        with tempfile.TemporaryDirectory() as tmp:
            result = await run_daily_digest(
                llm_client=llm, intel_repo=FakeIntelRepo({"finance": [_entry(1, "finance")]}), digest_repo=repo,
                story_repo=FakeStoryRepo(), markdown_archive=FakeArchive(Path(tmp)), uk_date="2026-12-07", now_ms=NOW_MS)
        self.assertEqual(result["status"], "empty")
        self.assertIn("都是昨天事件的重复报道。", result["telegram_chunks"][0])
        self.assertIn("看过 1 条候选", result["telegram_chunks"][0])


if __name__ == "__main__":
    unittest.main()
