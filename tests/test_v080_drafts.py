"""A briefing that was interrupted continues with the parts it had finished."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from src.pipeline.html_options import HtmlOptions
from src.common.schemas import (
    BriefStorySummary, EveningSelectionPlan, EveningStoryDossier, EveningStoryPlanItem, MorningItem, MorningPlan,
    MorningPlanItem, MorningSectionSummary,
)
from src.common.time_utils import now_utc_ms
from src.pipeline.digest_synthesizer import run_daily_digest
from src.pipeline.drafts import IssueDraft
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

    async def test_old_drafts_are_dropped(self) -> None:
        await IssueDraft(self.state, "2026-12-07-pm").save("plan", [1])
        fresh, old = IssueDraft(self.state, "2026-12-07-pm"), IssueDraft(self.state, "2026-12-07-pm")
        await fresh.load(self.now)
        await old.load(self.now + 4 * 3_600_000)
        self.assertEqual((fresh.part("plan"), old.part("plan")), ([1], None))
        self.assertEqual(await self.state.get_prefix("draft:"), {})


if __name__ == "__main__":
    unittest.main()
