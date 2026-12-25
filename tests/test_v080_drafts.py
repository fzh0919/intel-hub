"""A briefing that was interrupted continues with the parts it had finished."""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from src.pipeline.html_options import HtmlOptions
from src.common.schemas import (
    BriefStorySummary, EveningSelectionPlan, EveningStoryDossier, EveningStoryPlanItem, MorningItem, MorningPlan,
    MorningPlanItem, MorningSectionSummary,
)
from src.common.time_utils import now_utc_ms
from src.pipeline.digest_synthesizer import run_daily_digest
from src.pipeline.drafts import IssueDraft
from src.pipeline.llm_client import TransientLLMError
from src.pipeline.morning_digest import run_morning_brief
from src.storage.db.core import IntelDatabase
from src.storage.db.state_repo import StateRepo
from tests.test_l4_digests_v2 import (
    FakeArchive, FakeDigestRepo, FakeIntelRepo, FakeStoryRepo, ScriptedLLM, _entry, _topic_from_prompt,
)


class BrokenOnce(FakeDigestRepo):
    """Fails to store the first issue, as when the process is stopped at the very end."""

    def __init__(self) -> None:
        super().__init__()
        self.failures = 1

    async def commit_synthesized_digest(self, **kwargs: Any) -> int:
        if self.failures:
            self.failures -= 1
            raise RuntimeError("stopped")
        return await super().commit_synthesized_digest(**kwargs)


class DraftTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.db = IntelDatabase(":memory:")
        await self.db.init()
        self.addAsyncCleanup(self.db.close)
        self.state = StateRepo(self.db)
        self.now = now_utc_ms()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    async def _twice(self, run: Any, llm: ScriptedLLM, by_topic: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        options: dict[str, Any] = {
            "llm_client": llm, "intel_repo": FakeIntelRepo(by_topic), "digest_repo": BrokenOnce(),
            "story_repo": FakeStoryRepo(), "markdown_archive": FakeArchive(Path(self.tmp.name)),
            "uk_date": "2026-12-07", "now_ms": self.now, "state_repo": self.state, "options": HtmlOptions(enabled=False)}
        with self.assertRaises(RuntimeError):
            await run(**options)
        first = [call["stage"] for call in llm.calls]
        llm.calls.clear()
        result = await run(**options)
        self.assertEqual([call["stage"] for call in llm.calls], [])
        self.assertEqual(await self.state.get_prefix("draft:"), {})
        return result, first

    async def test_evening(self) -> None:
        llm = ScriptedLLM({
            "digest_select": EveningSelectionPlan(stories=[
                EveningStoryPlanItem(topic="finance", entry_ids=[1], headline_hint="甲"),
                EveningStoryPlanItem(topic="finance", entry_ids=[2], headline_hint="乙", tier="brief")]),
            "digest_dossier": EveningStoryDossier(headline="甲稿", verified_facts="甲事实。", perspectives="立场。"),
            "digest_brief": BriefStorySummary(headline="乙稿", brief="乙事实。")})
        result, first = await self._twice(
            run_daily_digest, llm, {"finance": [_entry(1, "finance"), _entry(2, "finance")]})
        self.assertEqual(sorted(first), ["digest_brief", "digest_dossier", "digest_select"])
        self.assertIn("甲事实", result["digest_markdown"])
        self.assertIn("乙事实", result["digest_markdown"])

    async def test_morning(self) -> None:
        def section(_system: str, user: str) -> MorningSectionSummary:
            topic = _topic_from_prompt(user)
            return MorningSectionSummary(topic=topic, overview="概览。", items=[
                MorningItem(story_code="M1", topic=topic, headline="甲稿", brief="甲事实。")])

        llm = ScriptedLLM({
            "morning_plan": MorningPlan(stories=[MorningPlanItem(topic="finance", entry_ids=[1], headline_hint="甲")]),
            "morning_brief": section})
        result, first = await self._twice(run_morning_brief, llm, {"finance": [_entry(1, "finance")]})
        self.assertEqual(first, ["morning_plan", "morning_brief"])
        self.assertIn("甲事实", result["digest_markdown"])

    async def _fallback_then_selected(self, run: Any, llm: ScriptedLLM, stage: str, plan: Any) -> FakeStoryRepo:
        """Run 1 cannot select and is stopped at the very end; run 2 selects another order."""
        def unavailable(_system: str, _user: str) -> Any:
            raise TransientLLMError("HTTP 503")

        stories = FakeStoryRepo()
        rows = [_entry(1, "finance", headline="苹果", score=6), _entry(2, "finance", headline="香蕉", score=6)]
        options: dict[str, Any] = {
            "llm_client": llm, "intel_repo": FakeIntelRepo({"finance": rows}), "digest_repo": BrokenOnce(),
            "story_repo": stories, "markdown_archive": FakeArchive(Path(self.tmp.name)),
            "uk_date": "2026-12-07", "now_ms": self.now, "state_repo": self.state, "options": HtmlOptions(enabled=False)}
        llm.handlers[stage] = unavailable
        with self.assertRaises(RuntimeError):
            await run(**options)
        llm.handlers[stage] = plan
        stories.replace_calls.clear()
        await run(**options)
        return stories

    async def test_evening_fallback_parts_are_not_reused(self) -> None:
        def name(user: str) -> str:
            return "苹果" if "苹果" in user else "香蕉"

        async def enrich(*, plan_items: list[EveningStoryPlanItem], **_: Any) -> tuple[dict[int, Any], dict[str, Any]]:
            return {index: {"facts_web": [{"title": "web", "url": f"https://web.example.com/{item.entry_ids[0]}"}]}
                    for index, item in enumerate(plan_items)}, {"per_story": {}}

        llm = ScriptedLLM({
            "digest_dossier": lambda _s, user: EveningStoryDossier(
                headline=f"{name(user)}稿", verified_facts=f"{name(user)}事实。", perspectives="立场。"),
            "digest_brief": lambda _s, user: BriefStorySummary(headline=f"{name(user)}稿", brief=f"{name(user)}事实。")})
        plan = EveningSelectionPlan(stories=[
            EveningStoryPlanItem(topic="finance", entry_ids=[2], headline_hint="香蕉"),
            EveningStoryPlanItem(topic="finance", entry_ids=[1], headline_hint="苹果", tier="brief")])
        with patch("src.pipeline.digest_synthesizer.enrich_evening_stories", enrich):
            saved = await self._fallback_then_selected(run_daily_digest, llm, "digest_select", plan)
        written = {tuple(story["entry_ids"]): story for story in saved.replace_calls[-1]["stories"]}
        self.assertEqual({ids: story["facts_text"] for ids, story in written.items()},
                         {(2,): "香蕉事实。", (1,): "苹果事实。"})
        self.assertIn("web.example.com/2", str(written[(2,)]))
        self.assertNotIn("web.example.com/1", str(written[(2,)]))

    async def test_morning_fallback_parts_are_not_reused(self) -> None:
        def section(_system: str, user: str) -> MorningSectionSummary:
            name = "苹果" if "苹果" in user else "香蕉"
            return MorningSectionSummary(topic="finance", overview="概览。", items=[
                MorningItem(story_code=code, topic="finance", headline=f"{name}稿", brief=f"{name}事实。")
                for code in sorted(set(re.findall(r"M[0-9]+", user)))])

        llm = ScriptedLLM({"morning_brief": section})
        plan = MorningPlan(stories=[MorningPlanItem(topic="finance", entry_ids=[2], headline_hint="香蕉")])
        saved = await self._fallback_then_selected(run_morning_brief, llm, "morning_plan", plan)
        self.assertEqual([(story["entry_ids"], story["facts_text"]) for story in saved.replace_calls[-1]["stories"]],
                         [([2], "香蕉事实。")])

    async def test_old_drafts_are_dropped(self) -> None:
        await IssueDraft(self.state, "2026-12-07-pm").save("plan", [1])
        fresh, old = IssueDraft(self.state, "2026-12-07-pm"), IssueDraft(self.state, "2026-12-07-pm")
        await fresh.load(self.now)
        await old.load(self.now + 4 * 3_600_000)
        self.assertEqual((fresh.part("plan"), old.part("plan")), ([1], None))
        self.assertEqual(await self.state.get_prefix("draft:"), {})


if __name__ == "__main__":
    unittest.main()
