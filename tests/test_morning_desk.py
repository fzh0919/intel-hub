"""Offline tests for the morning brief on the editor desk, and the /story rating line."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from src.bot.browse import Browser
from src.common.schemas import MorningItem, MorningPlan, MorningPlanItem, MorningSectionSummary
from src.common.topics import DEFAULT_TOPICS, configure_topics
from src.config import RankingConfig
from src.pipeline.desk_flow import FETCH_PER_TOPIC
from src.pipeline.desk_plan import _Answer, _PlanOutput
from src.pipeline.editor_desk import _DeskOutput, _Event
from src.pipeline.html_options import HtmlOptions
from src.pipeline.llm_client import TransientLLMError
from src.pipeline.morning_digest import run_morning_brief
from tests.test_v050_morning_brief import (
    NOW_MS, FakeArchive, FakeDigestRepo, FakeIntelRepo, FakeStoryRepo, ScriptedLLM, _entry, _memory_item,
)

RANKING = RankingConfig(reader_region="UK", interests="AI")
HOUR = 3_600_000


def _rated(*ids: int, w: int = 2, n: int = 2, fact: str = "") -> _Event:
    return _Event(ids=list(ids), e=fact or f"事件{ids[0]}", t=f"题材{ids[0]}", w=w, n=n, k="fact")


def _writer(_system: str, user: str) -> MorningSectionSummary:
    topic = re.search(r"topic '(\w+)'", user)[1]  # type: ignore[index]
    codes = re.findall(r'"story_code": "(M\d+)"', user)
    return MorningSectionSummary(topic=topic, overview=f"概览 {codes[0]}", items=[
        MorningItem(story_code=code, topic=topic, headline=f"标题{code}", brief=f"事实{code}。补充。")
        for code in codes])


def _llm(*events: _Event, answers: tuple[_Answer, ...] = (), **handlers: Any) -> ScriptedLLM:
    return ScriptedLLM({
        "editor_desk": _DeskOutput(events=list(events)),
        "morning_plan": _PlanOutput(events=list(answers)),
        "morning_brief": _writer, **handlers})


def _raise(_system: str, _user: str) -> Any:
    raise TransientLLMError("503")


class FakeState:
    def __init__(self) -> None:
        self.rows: dict[str, str] = {}

    async def get_prefix(self, prefix: str) -> dict[str, tuple[str, int]]:
        return {key: (value, NOW_MS) for key, value in self.rows.items() if key.startswith(prefix)}

    async def set(self, key: str, value: str) -> None:
        self.rows[key] = value

    async def delete_prefix(self, prefix: str) -> None:
        self.rows = {key: value for key, value in self.rows.items() if not key.startswith(prefix)}


class MorningDeskTests(unittest.IsolatedAsyncioTestCase):
    async def _run(
        self, llm: ScriptedLLM, rows: list[dict[str, Any]], *, memory: list[dict[str, Any]] | None = None,
        ranking: RankingConfig | None = RANKING, **kwargs: Any,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        by_topic: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_topic.setdefault(row["topic"], []).append(row)
        self.intel, self.stories = FakeIntelRepo(by_topic), FakeStoryRepo(memory)
        with tempfile.TemporaryDirectory() as tmp:
            result = await run_morning_brief(
                llm_client=llm, intel_repo=self.intel, digest_repo=FakeDigestRepo(), story_repo=self.stories,
                markdown_archive=FakeArchive(Path(tmp)), uk_date="2026-12-19", now_ms=NOW_MS,
                options=HtmlOptions(enabled=False), ranking=ranking, **kwargs)
        calls = self.stories.replace_calls
        return result, calls[-1]["stories"] if calls else []

    async def test_off_path_is_unchanged(self) -> None:
        plan = MorningPlan(stories=[MorningPlanItem(topic="finance", entry_ids=[1], headline_hint="旧选题")])
        llm = ScriptedLLM({"morning_plan": plan, "morning_brief": _writer})
        _, stories = await self._run(llm, [_entry(1, "finance")], ranking=None)
        self.assertEqual([call["stage"] for call in llm.calls], ["morning_plan", "morning_brief"])
        self.assertEqual(self.intel.recent_calls[0]["limit"], 80)
        self.assertNotIn("desk", stories[0]["enrichment_stats"])

    async def test_desk_merges_orders_and_saves_stats(self) -> None:
        rows = [_entry(1, "finance"), _entry(2, "finance"), _entry(3, "finance")]
        llm = _llm(_rated(1, w=2), _rated(2, 3, w=3, n=3, fact="央行降息"))
        result, stories = await self._run(llm, rows)
        self.assertEqual([call["stage"] for call in llm.calls], ["editor_desk", "morning_plan", "morning_brief"])
        self.assertEqual(self.intel.recent_calls[0]["limit"], FETCH_PER_TOPIC)
        self.assertEqual([story["story_code"] for story in stories], ["M1", "M2"])
        self.assertEqual(stories[0]["entry_ids"], [2, 3])
        self.assertIn('"headline_hint": "央行降息"', llm.calls[-1]["user_prompt"])
        desk = stories[0]["enrichment_stats"]["desk"]
        self.assertEqual((desk["world"], desk["novelty"], desk["hot"]), (3, 3, True))
        self.assertIn("evidence", stories[0]["enrichment_stats"])
        stats = result["repetition_stats"]
        self.assertEqual((stats["planned"], stats["in_run_merged"], stats["planner_fallback"]), (2, 1, False))

    async def test_desk_failure_uses_the_old_planner_and_its_pool(self) -> None:
        rows = [_entry(number, "finance") for number in range(1, 31)]
        plan = MorningPlan(stories=[MorningPlanItem(topic="finance", entry_ids=[1], headline_hint="旧选题")])
        llm = ScriptedLLM({"editor_desk": _raise, "morning_plan": plan, "morning_brief": _writer})
        with self.assertLogs("src.pipeline", level="WARNING"):
            _, stories = await self._run(llm, rows, source_soft_cap=4)
        planner = next(call for call in llm.calls if call["stage"] == "morning_plan")
        self.assertIs(planner["schema_cls"], MorningPlan)
        self.assertNotIn("finance synthetic entry 9\"", planner["user_prompt"])  # capped to 8 of one source
        self.assertEqual([story["entry_ids"] for story in stories], [[1]])
        self.assertNotIn("desk", stories[0]["enrichment_stats"])

    async def test_unchecked_drops_by_the_newest_report(self) -> None:
        old = NOW_MS - 2 * HOUR
        rows = [
            _entry(1, "finance", headline="Beta chip plant opens in Wales today", entities=["Beta Corp"]),
            _entry(2, "finance", headline="Beta chip plant opens in Wales", published_at_ms=old, entities=["Beta Corp"]),
            _entry(3, "finance", headline="Alpha merger approved by regulator", published_at_ms=old,
                   entities=["Alpha Corp"]),
        ]
        memory = [
            _memory_item(
                f"2026-12-18-pm:E{number}", "2026-12-18-pm", f"E{number}", headline=str(row["title_zh"]),
                entities=[row["entities"][0]["display_name"]])
            for number, row in enumerate(rows[1:], start=1)]
        llm = _llm(_rated(1, 2), _rated(3), morning_plan=_raise)
        with self.assertLogs("src.pipeline", level="INFO"):
            result, stories = await self._run(llm, rows, memory=memory)
        self.assertEqual([sorted(story["entry_ids"]) for story in stories], [[1, 2]])
        self.assertEqual(result["repetition_stats"]["stale_dropped"], 1)

    async def test_follow_up_is_one_line_and_last(self) -> None:
        memory = [_memory_item("2026-12-18-pm:E6", "2026-12-18-pm", "E6", storyline="rates")]
        llm = _llm(_rated(1, w=3, n=3), _rated(2), answers=(_Answer(no=1, follow_up_of="2026-12-18-pm:E6", new_fact="n"),))
        result, stories = await self._run(llm, [_entry(1, "finance"), _entry(2, "finance")], memory=memory)
        self.assertEqual([story["entry_ids"] for story in stories], [[2], [1]])
        self.assertEqual((stories[1]["follow_up_of"], stories[1]["storyline_key"]), ("2026-12-18-pm:E6", "rates"))
        self.assertIn("↻ 跟进", "\n".join(result["telegram_chunks"]))

    async def test_eight_stories_of_one_topic_are_all_written(self) -> None:
        rows = [_entry(number, "finance") for number in range(1, 9)]
        llm = _llm(*(_rated(number) for number in range(1, 9)))
        result, stories = await self._run(llm, rows)
        writers = [call["user_prompt"] for call in llm.calls if call["stage"] == "morning_brief"]
        self.assertEqual([len(re.findall(r'"story_code"', user)) for user in writers], [5, 3])
        self.assertEqual([story["story_code"] for story in stories], [f"M{n}" for n in range(1, 9)])
        self.assertTrue(all("desk" in story["enrichment_stats"] for story in stories))
        self.assertEqual(result["degraded_topics"], [])

    async def test_long_stories_keep_all_sources_after_writing(self) -> None:
        rows = [_entry(number, "finance") for number in range(1, 26)]
        llm = _llm(*(_rated(*range(start, start + 5)) for start in range(1, 26, 5)))
        _, stories = await self._run(llm, rows)
        self.assertEqual([len(story["entry_ids"]) for story in stories], [5] * 5)
        writer = llm.calls[-1]["user_prompt"]
        self.assertEqual(len(json.loads(re.search(r'"entry_ids": (\[[\d, ]*\])', writer)[1])), 2)  # type: ignore[index]

    async def test_total_and_topic_caps(self) -> None:
        rows = [_entry(number, "finance") for number in range(1, 7)]
        events = [_rated(number) for number in range(1, 7)]
        _, stories = await self._run(_llm(*events), rows, max_total_stories=4)
        self.assertEqual(len(stories), 4)
        self.addCleanup(configure_topics, DEFAULT_TOPICS)
        configure_topics([
            topic.model_copy(update={"max_stories": 2}) if topic.key == "finance" else topic
            for topic in DEFAULT_TOPICS])
        _, stories = await self._run(_llm(*events), rows)
        self.assertEqual(len(stories), 2)

    async def test_followed_and_muted_marks(self) -> None:
        rows = [
            {**_entry(1, "finance"), "muted": True, "followed": ""},
            {**_entry(2, "finance"), "muted": False, "followed": "Example Corp"},
        ]
        _, stories = await self._run(_llm(_rated(1), _rated(2)), rows)
        self.assertEqual([story["entry_ids"] for story in stories], [[2], [1]])
        self.assertEqual(stories[0]["enrichment_stats"]["followed"], "Example Corp")
        self.assertEqual(stories[1]["facts_text"], "事实M2。")  # muted: first sentence only

    async def test_a_retry_resumes_the_plan_and_keeps_stats(self) -> None:
        state = FakeState()
        rows = [_entry(1, "finance")]
        with self.assertLogs("src.pipeline", level="WARNING"), self.assertRaises(TransientLLMError):
            await self._run(_llm(_rated(1), morning_brief=_raise), rows, state_repo=state)
        llm = ScriptedLLM({"morning_brief": _writer})
        _, stories = await self._run(llm, rows, state_repo=state)
        self.assertEqual([call["stage"] for call in llm.calls], ["morning_brief"])
        self.assertEqual(stories[0]["enrichment_stats"]["desk"]["world"], 2)
        self.assertEqual(state.rows, {})

    async def test_quiet_day(self) -> None:
        llm = _llm(_rated(1, w=0, n=0))
        result, stories = await self._run(llm, [_entry(1, "finance")])
        self.assertEqual((result["status"], stories), ("empty", []))
        self.assertNotIn("morning_brief", [call["stage"] for call in llm.calls])


class StoryRatingLineTests(unittest.IsolatedAsyncioTestCase):
    async def _show(self, stats: dict[str, Any]) -> str:
        query = AsyncMock()
        query.get_story_for_deep_ask.return_value = {
            "uk_date": "2026-12-19", "story_code": "M1", "edition": "morning", "headline": "标题",
            "facts_text": "事实。", "enrichment_stats": stats}
        query.list_storyline.return_value = []
        return "\n".join((await Browser(query, None).story("2026-12-19 M1")).chunks)

    async def test_rating_line(self) -> None:
        desk = {"score": 55.6, "factor": 0.7, "hot": True, "world": 2, "reader": 0, "interest": 2, "novelty": 2}
        text = await self._show({"desk": desk})
        self.assertIn("评分 56：世界 2 · 本地 0 · 兴趣 2 · 新进展 2 · 折扣 ×0.7 · 重大", text)
        plain = await self._show({"desk": {**desk, "factor": 1.0, "hot": False}})
        self.assertNotIn("折扣", plain)
        self.assertNotIn("重大", plain)

    async def test_no_line_without_desk_data(self) -> None:
        self.assertNotIn("评分", await self._show({}))


if __name__ == "__main__":
    unittest.main()
