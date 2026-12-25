"""The evening digest through the editor desk, offline."""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from src.common.schemas import BriefStorySummary, EveningSelectionPlan, EveningStoryPlanItem
from src.config import RankingConfig
from src.pipeline.digest_synthesizer import run_daily_digest
from src.pipeline.html_options import HtmlOptions
from src.pipeline.llm_client import TransientLLMError
from tests.test_v050_evening_digest import (
    CUTOFF_MS, NOW_MS, FakeArchive, FakeDigestRepo, FakeIntelRepo, FakeStoryRepo,
    _dossier_result, _entry, _fake_enrichment,
)

BIG = {"w": 2, "n": 2}  # deep
SMALL = {"w": 1, "n": 1}  # brief
TRIVIAL = {"w": 0, "n": 1}  # below every score line
RANKING = RankingConfig()


def _row(entry_id: int, title: str, **extra: Any) -> dict[str, Any]:
    return {**_entry(entry_id), "title_zh": title, "url": f"https://outlet{entry_id}.example/a", **extra}


class DeskLLM:
    """Plays the desk (events given as title prefixes) and the follow-up check (answers by fact)."""

    def __init__(self, events: dict[str, dict[str, int]], answers: dict[str, dict[str, Any]] | None = None) -> None:
        self.events, self.answers = events, answers or {}
        self.calls: list[dict[str, Any]] = []
        self.fail: set[str] = set()
        self.old_plan = EveningSelectionPlan()

    async def complete_json(self, **kwargs: Any) -> Any:
        stage, schema, user = kwargs["stage"], kwargs["schema_cls"], kwargs["user_prompt"]
        self.calls.append(kwargs)
        if stage in self.fail:
            raise TransientLLMError("down")
        if stage == "editor_desk":
            table = re.findall(r"^(\d+) \| [^|]* \| [^|]* \| ([^|]+) \|", user, re.MULTILINE)
            return schema.model_validate({"events": [
                {"e": fact, "t": fact, "k": "fact", **rating,
                 "ids": [int(no) for no, title in table if title.strip().split("#")[0] == fact]}
                for fact, rating in self.events.items()]})
        if stage == "digest_select":
            if schema is EveningSelectionPlan:
                return self.old_plan
            found = re.findall(r'"no": (\d+), "fact": "([^"]*)"', user)
            return schema.model_validate(
                {"events": [{"no": int(no), **self.answers.get(fact, {})} for no, fact in found]})
        if stage == "digest_brief":
            return BriefStorySummary(headline="简讯标题", brief="简讯内容。")
        return _dossier_result("", "")

    def stages(self) -> list[str]:
        return [call["stage"] for call in self.calls]


class State:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[str, int]] = {}

    async def get_prefix(self, prefix: str) -> dict[str, tuple[str, int]]:
        return {key: value for key, value in self.rows.items() if key.startswith(prefix)}

    async def set(self, key: str, value: str) -> None:
        self.rows[key] = (value, NOW_MS)

    async def delete_prefix(self, prefix: str) -> None:
        self.rows = {key: value for key, value in self.rows.items() if not key.startswith(prefix)}


class MorningStoryRepo(FakeStoryRepo):
    def __init__(self, morning: list[dict[str, Any]], memory: list[dict[str, Any]] | None = None) -> None:
        super().__init__(memory=memory or [])
        self.morning = morning

    async def list_stories_for_run(self, run_key: str) -> list[dict[str, Any]]:
        return self.morning if run_key.endswith("-am") else []


def _memory(headline: str, **extra: Any) -> dict[str, Any]:
    return {"ref": "2026-12-18-pm:E1", "headline": headline, "storyline_key": "old-key", "topic": "headlines",
            "entities": ["Alpha Corp"], "facts_text": "old", "created_at_ms": CUTOFF_MS, **extra}


class EveningDeskTests(unittest.IsolatedAsyncioTestCase):
    async def _run(
        self, llm: DeskLLM, rows: list[dict[str, Any]], *, story_repo: Any = None, ranking: Any = RANKING,
        **extra: Any,
    ) -> tuple[dict[str, Any], FakeStoryRepo, FakeDigestRepo, FakeIntelRepo]:
        intel, stories = FakeIntelRepo({"headlines": rows}), story_repo or FakeStoryRepo()
        digests = extra.pop("digest_repo", None) or FakeDigestRepo()
        with tempfile.TemporaryDirectory() as tmp, patch(
            "src.pipeline.digest_synthesizer.enrich_evening_stories", new=_fake_enrichment
        ):
            res = await run_daily_digest(
                llm_client=llm, intel_repo=intel, digest_repo=digests, markdown_archive=FakeArchive(Path(tmp)),
                story_repo=stories, uk_date="2026-12-19", now_ms=NOW_MS, options=HtmlOptions(enabled=False),
                ranking=ranking, **extra)
        return res, stories, digests, intel

    def _saved(self, stories: FakeStoryRepo) -> dict[tuple[int, ...], dict[str, Any]]:
        return {tuple(s["entry_ids"]): s for s in stories.replace_calls[-1]["stories"]}

    async def test_off_path_makes_no_desk_call(self) -> None:
        llm = DeskLLM({})
        llm.old_plan = EveningSelectionPlan(stories=[
            EveningStoryPlanItem(topic="headlines", headline_hint="旧路径", entry_ids=[1])])
        _, stories, _, intel = await self._run(llm, [_row(1, "A")], ranking=None)
        self.assertEqual(llm.stages(), ["digest_select", "digest_dossier"])
        self.assertEqual([call["limit_per_topic"] for call in intel.calls], [40])
        self.assertNotIn("desk", self._saved(stories)[(1,)]["enrichment_stats"])

    async def test_desk_end_to_end(self) -> None:
        llm = DeskLLM({"Small": SMALL, "Big": BIG, "Trivial": TRIVIAL, "Low": SMALL, "Huge": {"w": 3, "n": 2},
                       "Large": BIG})
        rows = [_row(n, title) for n, title in enumerate(["Small", "Big", "Trivial", "Low", "Huge", "Large"], start=1)]
        res, stories, digests, intel = await self._run(llm, rows)
        saved = stories.replace_calls[-1]["stories"]
        self.assertEqual(
            [(s["entry_ids"], s["tier"]) for s in saved],
            [([5], "deep"), ([2], "deep"), ([6], "deep"), ([1], "brief"), ([4], "brief")])
        self.assertEqual([call["limit_per_topic"] for call in intel.calls], [40, 600])
        self.assertEqual(saved[0]["enrichment_stats"]["desk"]["theme"], "Huge")
        self.assertIn("evidence", saved[0]["enrichment_stats"])
        self.assertNotIn(3, digests.commits[-1]["entry_ids"])
        self.assertEqual(res["entry_count"], 5)

    async def test_desk_failure_uses_old_path(self) -> None:
        llm = DeskLLM({})
        llm.fail = {"editor_desk"}
        llm.old_plan = EveningSelectionPlan(stories=[
            EveningStoryPlanItem(topic="headlines", headline_hint="旧路径", entry_ids=[1])])
        with self.assertLogs("src.pipeline.digest_synthesizer", "WARNING"):
            res, stories, _, _ = await self._run(llm, [_row(1, "A")])
        self.assertEqual(res["status"], "synthesized")
        self.assertEqual(llm.stages(), ["editor_desk", "digest_select", "digest_dossier"])
        self.assertEqual(list(self._saved(stories)), [(1,)])

    async def test_unchecked_follow_ups_filter_repeats_locally(self) -> None:
        llm = DeskLLM({"Old merger news": BIG, "Fresh event": BIG})
        llm.fail = {"digest_select"}
        entities = ["Alpha Corp"]
        rows = [_row(1, "Old merger news", published_at_ms=CUTOFF_MS - 1000, entities=entities),
                _row(2, "Fresh event")]
        _, stories, _, _ = await self._run(llm, rows, story_repo=FakeStoryRepo(memory=[_memory("Old merger news")]))
        saved = self._saved(stories)
        self.assertEqual(list(saved), [(2,)])
        self.assertEqual(saved[(2,)]["community_query"], "")

    async def test_follow_up_stays_brief_and_major_turn_is_deep(self) -> None:
        ref = "2026-12-18-pm:E1"
        llm = DeskLLM({"Plain": BIG, "Turn": BIG}, {
            "Plain": {"follow_up_of": ref, "new_fact": "n"}, "Turn": {"follow_up_of": ref, "major_turn": True}})
        _, stories, _, _ = await self._run(
            llm, [_row(1, "Plain"), _row(2, "Turn")], story_repo=FakeStoryRepo(memory=[_memory("x")]))
        saved = self._saved(stories)
        # Both continue one earlier story, but they stay two stories.
        self.assertEqual({ids: story["tier"] for ids, story in saved.items()}, {(2,): "deep", (1,): "brief"})
        llm.answers = {"Plain": {"follow_up_of": ref, "new_fact": "n", "storyline_key": "k"}}
        _, stories, _, _ = await self._run(
            llm, [_row(1, "Plain")], story_repo=FakeStoryRepo(memory=[_memory("x", storyline_key="")]))
        self.assertEqual(self._saved(stories)[(1,)]["tier"], "brief")

    async def test_muted_is_never_deep(self) -> None:
        llm = DeskLLM({"Muted": BIG})
        _, stories, _, _ = await self._run(llm, [_row(1, "Muted", muted=True)])
        self.assertEqual(self._saved(stories)[(1,)]["tier"], "brief")

    async def test_morning_story_is_upgraded_or_skipped(self) -> None:
        morning = [{"story_code": "M1", "headline": "早报", "entry_ids": [1], "storyline_key": "am-key",
                    "facts_text": "f", "created_at_ms": CUTOFF_MS}]
        ref = "2026-12-19-am:M1"
        rows = [_row(1, "Repeat"), _row(2, "Other")]
        llm = DeskLLM({"Repeat": BIG, "Other": BIG}, {"Repeat": {"follow_up_of": ref, "new_fact": "n"}})
        _, stories, _, _ = await self._run(llm, rows, story_repo=MorningStoryRepo(morning))
        upgraded = self._saved(stories)[(1,)]
        self.assertEqual(
            (upgraded["tier"], upgraded["upgraded_from_morning"], upgraded["follow_up_of"], upgraded["storyline_key"]),
            ("deep", True, "", "am-key"))
        llm.answers = {"Repeat": {"follow_up_of": ref, "skip": True}}
        res, stories, _, _ = await self._run(llm, rows, story_repo=MorningStoryRepo(morning))
        self.assertEqual(list(self._saved(stories)), [(2,)])
        self.assertEqual(res["repetition_stats"]["stale_dropped"], 1)

    async def test_all_members_are_used_and_draft_resumes(self) -> None:
        class Broken(FakeDigestRepo):
            async def commit_synthesized_digest(self, **kwargs: Any) -> int:
                raise RuntimeError("disk full")

        rows = [_row(n, f"Flood#{n}") for n in range(1, 15)]
        llm, state = DeskLLM({"Flood": BIG}), State()
        with self.assertRaises(RuntimeError):
            await self._run(llm, rows, digest_repo=Broken(), state_repo=state)
        llm.calls.clear()
        _, stories, digests, _ = await self._run(llm, rows, state_repo=state)
        self.assertEqual(llm.stages(), [])
        (ids, story), = self._saved(stories).items()
        self.assertEqual(len(ids), 10)
        self.assertEqual(sorted(digests.commits[-1]["entry_ids"]), list(range(1, 15)))
        self.assertEqual(story["enrichment_stats"]["desk"]["theme"], "Flood")

    async def test_quiet_day(self) -> None:
        res, _, digests, _ = await self._run(DeskLLM({"Trivial": TRIVIAL}), [_row(1, "Trivial")])
        self.assertEqual(res["status"], "empty")
        self.assertEqual(digests.commits[-1]["entry_ids"], [])
        self.assertIn("分数线", res["digest_markdown"])


if __name__ == "__main__":
    unittest.main()
