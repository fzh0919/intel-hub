"""Offline tests for v0.2.0 morning brief, evening deep digest, and weekly trajectory review."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from src.common.schemas import (
    EveningSelectionPlan,
    EveningStoryDossier,
    EveningStoryPlanItem,
    MorningItem,
    MorningPlan,
    MorningPlanItem,
    MorningSectionSummary,
    WeeklyMetaResult,
    WeeklyTrajectoryItem,
)
from src.pipeline.briefing_prompts import build_evening_selection_prompts, build_story_dossier_prompts
from src.pipeline.digest_synthesizer import _story_links, run_daily_digest
from src.pipeline.llm_client import SchemaValidationError, TransientLLMError
from src.pipeline.morning_digest import _truncate_sentence, run_morning_brief
from src.pipeline.weekly_meta import run_weekly_meta

NOW_MS = 1_796_567_520_000
MORNING_KEY = "2026-12-07-am"
EVENING_KEY = "2026-12-07-pm"


def _entry(
    entry_id: int,
    topic: str,
    *,
    url: str | None = None,
    headline: str | None = None,
    summary: str | None = None,
    score: int = 8,
    storyline: str = "",
) -> dict[str, Any]:
    return {
        "id": entry_id,
        "topic": topic,
        "title_zh": headline or f"{topic} 头条 {entry_id}",
        "summary_zh": summary or f"{topic} 条目 {entry_id} 的核心事实与背景。",
        "key_claims": [f"claim {entry_id}"],
        "stance": "INFO",
        "importance_score": score,
        "source_type": "rss",
        "source_id": "feed",
        "url": url if url is not None else f"https://news.example.com/{entry_id}",
        "published_at_ms": NOW_MS - entry_id * 60_000,
        "published_at_estimated": False,
        "storyline_key": storyline,
    }


class FakeDigestRepo:
    def __init__(self) -> None:
        self.digests: dict[str, dict[str, Any]] = {}
        self.commits: list[dict[str, Any]] = []
        self.weekly: dict[str, dict[str, Any]] = {}

    async def get_digest(self, uk_date: str | None = None) -> dict[str, Any] | None:
        if uk_date is None:
            return next(iter(self.digests.values()), None)
        return self.digests.get(uk_date)

    async def commit_synthesized_digest(self, **kwargs: Any) -> int:
        self.commits.append(dict(kwargs))
        uk_date = str(kwargs["uk_date"])
        self.digests[uk_date] = {
            "uk_date": uk_date,
            "status": "SYNTHESIZED",
            "item_count": len(kwargs["entry_ids"]),
            "digest_markdown": kwargs["digest_markdown"],
            "archive_path": kwargs["archive_path"],
            "telegram_chunks_json": json.dumps(kwargs.get("telegram_chunks") or [], ensure_ascii=False),
            "sent_chunks": 0,
        }
        return len(kwargs["entry_ids"])

    async def get_weekly_review(self, week_key: str) -> dict[str, Any] | None:
        return self.weekly.get(week_key)

    async def save_weekly_review(self, **kwargs: Any) -> None:
        self.weekly[str(kwargs["week_key"])] = dict(kwargs)

    async def list_recent_digests(self, since_uk_date: str, limit: int = 7) -> list[dict[str, Any]]:
        _ = (since_uk_date, limit)
        return []


class FakeIntelRepo:
    def __init__(self, by_topic: dict[str, list[dict[str, Any]]], weekly: list[dict[str, Any]] | None = None) -> None:
        self.by_topic = by_topic
        self.weekly = weekly or []
        self.recent_calls: list[dict[str, Any]] = []
        self.raw_calls: list[list[int]] = []

    async def fetch_recent_by_topic(
        self,
        *,
        since_ms: int,
        min_score: int = 6,
        limit_per_topic: int = 12,
        exclude_source_ids: tuple[str, ...] = (),
        exclude_claimed: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        self.recent_calls.append(
            {
                "since_ms": since_ms,
                "min_score": min_score,
                "limit": limit_per_topic,
                "exclude_source_ids": exclude_source_ids,
                "exclude_claimed": exclude_claimed,
            }
        )
        return self.by_topic

    async def fetch_unassigned_for_digest(
        self, min_score: int, limit_per_topic: int = 25, exclude_source_ids: tuple[str, ...] = (),
        **kwargs: Any,
    ) -> dict[str, list[dict[str, Any]]]:
        _ = (min_score, limit_per_topic, exclude_source_ids, kwargs)
        return self.by_topic

    async def get_entries_with_raw(self, intel_ids: list[int]) -> list[dict[str, Any]]:
        self.raw_calls.append(list(intel_ids))
        rows = {int(row["id"]): row for rows in self.by_topic.values() for row in rows}
        return [
            {**rows[item], "raw_text": f"full raw text for {item}"}
            for item in intel_ids
            if item in rows
        ]

    async def fetch_recent_for_weekly(
        self, since_ms: int, min_score: int = 6, limit: int = 80
    ) -> list[dict[str, Any]]:
        _ = (since_ms, min_score, limit)
        return self.weekly


class FakeStoryRepo:
    def __init__(
        self,
        *,
        morning: list[dict[str, Any]] | None = None,
        recent: list[dict[str, Any]] | None = None,
    ) -> None:
        self.morning = morning or []
        self.recent = recent or []
        self.replace_calls: list[dict[str, Any]] = []
        self.run_lookups: list[str] = []
        self.recent_calls: list[dict[str, Any]] = []

    async def replace_run_stories(
        self,
        run_key: str,
        uk_date: str,
        edition: str,
        stories: list[dict[str, Any]],
        *,
        created_at_ms: int | None = None,
    ) -> int:
        self.replace_calls.append({
            "run_key": run_key,
            "uk_date": uk_date,
            "edition": edition,
            "stories": stories,
            "created_at_ms": created_at_ms,
        })
        return len(stories)

    async def list_stories_for_run(self, run_key: str) -> list[dict[str, Any]]:
        self.run_lookups.append(run_key)
        return self.morning

    async def list_recent_stories(
        self,
        *,
        since_ms: int,
        edition: str | None = "evening",
        limit: int = 100,
        tier: str | None = None,
    ) -> list[dict[str, Any]]:
        self.recent_calls.append(
            {"since_ms": since_ms, "edition": edition, "limit": limit, "tier": tier}
        )
        if tier:
            return [s for s in self.recent if str(s.get("tier") or "deep") == tier]
        return self.recent


class FakeArchive:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.daily: dict[str, str] = {}
        self.weekly: dict[str, str] = {}

    def write_daily(self, uk_date: str, content: str) -> Path:
        self.daily[uk_date] = content
        target = self.root / f"{uk_date}.md"
        target.write_text(content, encoding="utf-8")
        return target

    def write_weekly(self, week_key: str, content: str) -> Path:
        self.weekly[week_key] = content
        target = self.root / f"{week_key}.md"
        target.write_text(content, encoding="utf-8")
        return target


class ScriptedLLM:
    """Minimal complete_json stand-in; handlers may return models or raise."""

    def __init__(self, handlers: dict[str, Any]) -> None:
        self.handlers = handlers
        self.calls: list[dict[str, Any]] = []

    async def complete_json(
        self,
        *,
        stage: str,
        system_prompt: str,
        user_prompt: str,
        schema_cls: Any,
        max_tokens: int = 2048,
        **kwargs: Any,
    ) -> Any:
        _ = kwargs
        self.calls.append({
            "stage": stage,
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "schema_cls": schema_cls,
            "max_tokens": max_tokens,
        })
        handler = self.handlers[stage]
        if callable(handler):
            return handler(system_prompt, user_prompt)
        return handler


def _topic_from_prompt(user_prompt: str) -> str:
    for topic in ("headlines", "politics", "finance", "tech_ai"):
        if f"topic '{topic}'" in user_prompt:
            return topic
    return "headlines"


def _by_topic_four() -> dict[str, list[dict[str, Any]]]:
    return {
        "headlines": [_entry(1, "headlines", storyline="fed-cut"), _entry(2, "headlines")],
        "politics": [_entry(3, "politics"), _entry(4, "politics")],
        "finance": [_entry(5, "finance"), _entry(6, "finance")],
        "tech_ai": [_entry(7, "tech_ai"), _entry(8, "tech_ai")],
    }


async def _fake_enrichment(**kwargs: Any) -> tuple[dict[int, dict[str, list[dict[str, Any]]]], dict[str, int]]:
    plans = kwargs["plan_items"]
    buckets = {
        idx: {
            "facts_web": [{"title": f"fact {idx}", "url": f"https://facts.example/{idx}"}],
            "community_web": [{"title": f"community {idx}", "url": f"https://reddit.example/{idx}"}],
            "expert_web": [],
        }
        for idx in range(len(plans))
    }
    return buckets, {"calls_attempted": 8, "calls_succeeded": 8, "budget_capped": 0}


class DigestsV2Tests(unittest.IsolatedAsyncioTestCase):
    async def test_morning_brief_codes_archive_and_no_claim(self) -> None:
        by_topic = {
            "headlines": [_entry(101, "headlines", headline="Fed <script> 降息", url="javascript:alert(1)")],
            "finance": [_entry(102, "finance", headline="NVDA 财报", url="https://ok.example/nvda")],
        }
        def section(_sys: str, user: str) -> MorningSectionSummary:
            topic = _topic_from_prompt(user)
            if topic == "finance":
                return MorningSectionSummary(
                    topic="finance", overview="金融板块隔夜偏强。",
                    items=[MorningItem(
                        story_code="M2", topic="finance", headline="NVDA 财报",
                        brief="营收超预期 & 指引上调", entry_ids=[102],
                    )],
                )
            return MorningSectionSummary(
                topic="headlines", overview="头条聚焦央行 <政策>。",
                items=[MorningItem(
                    story_code="M1", topic="headlines", headline="Fed <script> 降息",
                    brief="核心事实，id 999 是编造的。", entry_ids=[101, 999],
                )],
            )

        plan = MorningPlan(stories=[
            MorningPlanItem(topic="headlines", entry_ids=[101], headline_hint="央行降息"),
            MorningPlanItem(topic="finance", entry_ids=[102], headline_hint="NVDA 财报"),
        ])
        llm = ScriptedLLM({"morning_plan": plan, "morning_brief": section})
        digest_repo, story_repo = FakeDigestRepo(), FakeStoryRepo()

        intel_repo = FakeIntelRepo(by_topic)
        with tempfile.TemporaryDirectory() as tmp:
            archive = FakeArchive(Path(tmp))
            res = await run_morning_brief(
                llm_client=llm, intel_repo=intel_repo, digest_repo=digest_repo,
                story_repo=story_repo, markdown_archive=archive,
                uk_date="2026-12-07", now_ms=NOW_MS,
                exclude_source_ids=("rss_noahpinion",),
            )

            self.assertEqual(res["status"], "synthesized")
            self.assertEqual(intel_repo.recent_calls[-1]["exclude_source_ids"], ("rss_noahpinion",))
            self.assertTrue(intel_repo.recent_calls[-1]["exclude_claimed"])
            self.assertEqual(res["uk_date"], MORNING_KEY)
            self.assertFalse(res["planner_fallback"])
            self.assertEqual(res["repetition_stats"]["planned"], 2)
            self.assertTrue(res["archive_path"].endswith("2026-12-07-am.md"))
            self.assertIn(MORNING_KEY, archive.daily)

        commit = digest_repo.commits[-1]
        self.assertEqual(commit["uk_date"], MORNING_KEY)
        self.assertIs(commit["claim_entries"], False)
        self.assertNotIn(999, commit["entry_ids"])
        self.assertTrue(all(c.get("claim_entries") is False for c in digest_repo.commits))

        stories = story_repo.replace_calls[-1]["stories"]
        self.assertEqual([s["story_code"] for s in stories], ["M1", "M2"])
        self.assertEqual([s["topic"] for s in stories], ["headlines", "finance"])
        self.assertEqual(stories[0]["entry_ids"], [101])

        joined = "\n".join(res["telegram_chunks"])
        self.assertLessEqual(len(res["telegram_chunks"]), 2)
        self.assertIn("早报速览 · 2026-12-07", joined)
        self.assertIn("&lt;script&gt;", joined)
        self.assertNotIn("javascript:", joined)
        self.assertNotIn("<script>", joined)
        self.assertIn('href="https://ok.example/nvda"', joined)
        self.assertIn("M1", joined)
        self.assertIn("回复 /ask M1", joined)
        self.assertIn("## 全球头条 (`headlines`)", res["digest_markdown"])
        self.assertIn("## 金融与宏观 (`finance`)", res["digest_markdown"])

    async def test_morning_brief_llm_failure_ships_deterministic_fallback(self) -> None:
        long_summary = "隔夜核心事实。" + "补充细节与背景。" * 120
        by_topic = {"headlines": [_entry(201, "headlines", headline="隔夜要闻甲", summary=long_summary)]}

        def boom(_sys: str, _usr: str) -> Any:
            raise SchemaValidationError("bad morning json")

        llm = ScriptedLLM({
            "morning_plan": MorningPlan(stories=[MorningPlanItem(
                topic="headlines", entry_ids=[201], headline_hint="隔夜要闻甲")]),
            "morning_brief": boom,
        })
        digest_repo, story_repo = FakeDigestRepo(), FakeStoryRepo()
        with tempfile.TemporaryDirectory() as tmp:
            res = await run_morning_brief(
                llm_client=llm, intel_repo=FakeIntelRepo(by_topic), digest_repo=digest_repo,
                story_repo=story_repo, markdown_archive=FakeArchive(Path(tmp)),
                uk_date="2026-12-07", now_ms=NOW_MS,
            )
        self.assertEqual(res["status"], "synthesized")
        self.assertEqual(res["entry_count"], 1)
        self.assertEqual(res["degraded_topics"], ["headlines"])
        self.assertIn("隔夜要闻甲", res["telegram_chunks"][0])
        self.assertIn("⚠️", res["telegram_chunks"][0])
        self.assertIs(digest_repo.commits[-1]["claim_entries"], False)
        brief = story_repo.replace_calls[-1]["stories"][0]["facts_text"]
        self.assertEqual(brief, long_summary)
        self.assertTrue(brief.endswith("。"))
        self.assertNotIn("…", brief)

    async def test_morning_brief_hydrates_raw_text_per_topic(self) -> None:
        by_topic = {"headlines": [_entry(301, "headlines")]}

        def section(_sys: str, user: str) -> MorningSectionSummary:
            topic = _topic_from_prompt(user)
            return MorningSectionSummary(
                topic=topic, overview="概览",
                items=[MorningItem(story_code="M1", topic=topic, headline="头条", brief="事实")],
            )

        llm = ScriptedLLM({
            "morning_plan": MorningPlan(stories=[MorningPlanItem(
                topic="headlines", entry_ids=[301], headline_hint="头条")]),
            "morning_brief": section,
        })
        intel_repo = FakeIntelRepo(by_topic)
        with tempfile.TemporaryDirectory() as tmp:
            res = await run_morning_brief(
                llm_client=llm, intel_repo=intel_repo, digest_repo=FakeDigestRepo(),
                story_repo=FakeStoryRepo(), markdown_archive=FakeArchive(Path(tmp)),
                uk_date="2026-12-07", now_ms=NOW_MS,
            )
        self.assertEqual(res["status"], "synthesized")
        self.assertEqual(intel_repo.raw_calls, [[301]])
        self.assertTrue(any("full raw text for 301" in call["user_prompt"] for call in llm.calls))
        self.assertEqual([call["stage"] for call in llm.calls], ["morning_plan", "morning_brief"])
        self.assertIs(llm.calls[0]["schema_cls"], MorningPlan)
        self.assertTrue(all(call["schema_cls"] is MorningSectionSummary for call in llm.calls[1:]))

    async def test_morning_brief_renders_multisource_links_with_labels(self) -> None:
        rss = _entry(401, "headlines", url="https://news.example.com/a")
        hn = _entry(402, "headlines", url="https://news.ycombinator.com/item?id=2")
        hn["source_type"] = "hn"
        reddit = _entry(403, "headlines", url="https://reddit.com/r/x/comments/1")
        reddit["source_type"] = "reddit"
        by_topic = {"headlines": [rss, hn, reddit]}

        def section(_sys: str, user: str) -> MorningSectionSummary:
            topic = _topic_from_prompt(user)
            return MorningSectionSummary(
                topic=topic, overview="概览",
                items=[MorningItem(
                    story_code="M1", topic=topic, headline="合并故事",
                    brief="多源综合事实。", entry_ids=[401, 402, 403],
                )],
            )

        llm = ScriptedLLM({
            "morning_plan": MorningPlan(stories=[MorningPlanItem(
                topic="headlines", entry_ids=[401, 402, 403], headline_hint="合并故事")]),
            "morning_brief": section,
        })
        with tempfile.TemporaryDirectory() as tmp:
            res = await run_morning_brief(
                llm_client=llm, intel_repo=FakeIntelRepo(by_topic), digest_repo=FakeDigestRepo(),
                story_repo=FakeStoryRepo(), markdown_archive=FakeArchive(Path(tmp)),
                uk_date="2026-12-07", now_ms=NOW_MS,
            )
        joined = "\n".join(res["telegram_chunks"])
        self.assertIn('href="https://news.example.com/a"', joined)
        self.assertIn('href="https://news.ycombinator.com/item?id=2"', joined)
        self.assertIn('href="https://reddit.com/r/x/comments/1"', joined)
        self.assertIn("HN", joined)
        self.assertIn("Reddit", joined)
        self.assertIn("M1:", joined)

    async def test_morning_brief_long_stories_not_deleted(self) -> None:
        by_topic = {
            topic: [_entry(500 + idx * 10 + i, topic) for i in range(5)]
            for idx, topic in enumerate(("headlines", "politics", "finance", "tech_ai"))
        }

        def section(_sys: str, user: str) -> MorningSectionSummary:
            topic = _topic_from_prompt(user)
            rows = by_topic.get(topic) or []
            base = {"headlines": 0, "politics": 5, "finance": 10, "tech_ai": 15}[topic]
            items = [
                MorningItem(
                    story_code=f"M{base + idx}", topic=topic, headline=f"{topic} 故事 {idx}",
                    brief=("详细事实与背景。" * 200)[:1200], entry_ids=[int(row["id"])],
                )
                for idx, row in enumerate(rows[:5], start=1)
            ]
            return MorningSectionSummary(topic=topic, overview="详细概览。", items=items)

        plan = MorningPlan(stories=[
            MorningPlanItem(topic=topic, entry_ids=[int(row["id"])], headline_hint=f"{topic} {idx}")
            for topic in ("headlines", "politics", "finance", "tech_ai")
            for idx, row in enumerate(by_topic.get(topic) or [], start=1)
        ])
        llm = ScriptedLLM({"morning_plan": plan, "morning_brief": section})
        with tempfile.TemporaryDirectory() as tmp:
            res = await run_morning_brief(
                llm_client=llm, intel_repo=FakeIntelRepo(by_topic), digest_repo=FakeDigestRepo(),
                story_repo=FakeStoryRepo(), markdown_archive=FakeArchive(Path(tmp)),
                uk_date="2026-12-07", now_ms=NOW_MS, max_total_stories=20,
            )
        joined = "".join(res["telegram_chunks"])
        for code in range(1, 21):
            self.assertIn(f"[M{code}]", joined)
        self.assertGreater(len(res["telegram_chunks"]), 2)
        self.assertNotIn("完整内容见归档", joined)

    async def test_morning_partial_topic_failure_degrades_only_failing_topic(self) -> None:
        long_summary = "金融事实一。" + "更多细节。" * 150
        by_topic = {
            "headlines": [_entry(601, "headlines", headline="头条正常")],
            "finance": [_entry(602, "finance", headline="金融降级", summary=long_summary)],
        }

        def section(_sys: str, user: str) -> MorningSectionSummary:
            topic = _topic_from_prompt(user)
            if topic == "finance":
                raise TransientLLMError("upstream timeout")
            return MorningSectionSummary(
                topic=topic, overview="头条来自 LLM。",
                items=[MorningItem(
                    story_code="M1", topic=topic, headline="头条正常",
                    brief="LLM 事实。", entry_ids=[601],
                )],
            )

        plan = MorningPlan(stories=[
            MorningPlanItem(topic="headlines", entry_ids=[601], headline_hint="头条正常"),
            MorningPlanItem(topic="finance", entry_ids=[602], headline_hint="金融降级"),
        ])
        llm = ScriptedLLM({"morning_plan": plan, "morning_brief": section})
        story_repo = FakeStoryRepo()
        with tempfile.TemporaryDirectory() as tmp:
            res = await run_morning_brief(
                llm_client=llm, intel_repo=FakeIntelRepo(by_topic), digest_repo=FakeDigestRepo(),
                story_repo=story_repo, markdown_archive=FakeArchive(Path(tmp)),
                uk_date="2026-12-07", now_ms=NOW_MS,
            )
        self.assertEqual(res["status"], "synthesized")
        self.assertEqual(res["degraded_topics"], ["finance"])
        self.assertIn("降级摘要", "\n".join(res["telegram_chunks"]))
        stories = story_repo.replace_calls[-1]["stories"]
        finance_story = next(story for story in stories if story["topic"] == "finance")
        self.assertEqual(finance_story["headline"], "金融降级")
        self.assertEqual(finance_story["facts_text"], long_summary)
        self.assertTrue(finance_story["facts_text"].endswith("。"))
        self.assertFalse(finance_story["facts_text"].endswith("…"))
        self.assertTrue(any(story["topic"] == "headlines" and story["facts_text"] == "LLM 事实。" for story in stories))

    async def test_morning_all_writer_failure_degrades_from_plan(self) -> None:
        by_topic = {
            "headlines": [_entry(701, "headlines", headline="头条计划", summary="头条摘要。")],
            "finance": [_entry(702, "finance", headline="金融计划", summary="金融摘要。")],
        }

        def boom(_sys: str, _usr: str) -> Any:
            raise TransientLLMError("upstream 503")

        plan = MorningPlan(stories=[
            MorningPlanItem(topic="headlines", entry_ids=[701], headline_hint="头条计划"),
            MorningPlanItem(topic="finance", entry_ids=[702], headline_hint="金融计划"),
        ])
        digest_repo = FakeDigestRepo()
        story_repo = FakeStoryRepo()
        with tempfile.TemporaryDirectory() as tmp:
            res = await run_morning_brief(
                llm_client=ScriptedLLM({"morning_plan": plan, "morning_brief": boom}),
                intel_repo=FakeIntelRepo(by_topic),
                digest_repo=digest_repo, story_repo=story_repo,
                markdown_archive=FakeArchive(Path(tmp)),
                uk_date="2026-12-07", now_ms=NOW_MS,
            )
        self.assertEqual(res["status"], "synthesized")
        self.assertEqual(res["degraded_topics"], ["headlines", "finance"])
        self.assertEqual(res["entry_count"], 2)
        self.assertEqual(len(digest_repo.commits), 1)
        stories = story_repo.replace_calls[-1]["stories"]
        self.assertEqual([story["headline"] for story in stories], ["头条计划", "金融计划"])
        self.assertEqual([story["facts_text"] for story in stories], ["头条摘要。", "金融摘要。"])

    def test_truncate_sentence_respects_boundaries(self) -> None:
        text = "细节" * 60 + "。" + "尾巴" * 100
        out = _truncate_sentence(text, limit=200)
        self.assertTrue(out.endswith("。"))
        self.assertLessEqual(len(out), 200)
        clipped = _truncate_sentence("无标点" * 100, limit=50)
        self.assertTrue(clipped.endswith("…"))
        self.assertLessEqual(len(clipped), 50)

    async def test_evening_digest_four_topic_messages_and_claim(self) -> None:
        morning = [{
            "story_code": "M1", "topic": "headlines", "headline": "Fed 降息落地",
            "brief": "早报简述", "storyline_key": "fed-cut", "entry_ids": [1],
        }]
        plan = EveningSelectionPlan(stories=[
            EveningStoryPlanItem(
                topic="headlines", headline_hint="Fed 降息落地", entry_ids=[1, 2],
                storyline_key="fed-cut", upgraded_from_morning=True,
                fact_query="Fed rate cut", community_query="Fed cut debate", expert_query="Fed analysis",
            ),
            EveningStoryPlanItem(topic="politics", headline_hint="EU 峰会", entry_ids=[3]),
            EveningStoryPlanItem(topic="finance", headline_hint="NVDA 财报", entry_ids=[5]),
            EveningStoryPlanItem(
                topic="tech_ai", headline_hint="GitHub 前沿项目", entry_ids=[7],
                is_github_spotlight=True,
            ),
        ])
        dossier_count = {"n": 0}

        def dossier(_sys: str, _usr: str) -> EveningStoryDossier:
            dossier_count["n"] += 1
            n = dossier_count["n"]
            return EveningStoryDossier(
                headline=f"深度故事 {n}", verified_facts="事实层 <b> 细节",
                perspectives="立场层内容", community_and_experts="社区与大佬观点",
            )

        llm = ScriptedLLM({"digest_select": plan, "digest_dossier": dossier})
        digest_repo = FakeDigestRepo()
        story_repo = FakeStoryRepo(morning=morning)
        enrich_calls: list[dict[str, Any]] = []

        async def capture_enrichment(**kwargs: Any) -> Any:
            enrich_calls.append(kwargs)
            return await _fake_enrichment(**kwargs)

        with tempfile.TemporaryDirectory() as tmp, patch(
            "src.pipeline.digest_synthesizer.enrich_evening_stories", new=capture_enrichment
        ):
            res = await run_daily_digest(
                llm_client=llm, intel_repo=FakeIntelRepo(_by_topic_four()), digest_repo=digest_repo,
                markdown_archive=FakeArchive(Path(tmp)), story_repo=story_repo,
                web_search=object(), uk_date="2026-12-07", now_ms=NOW_MS,
                tavily_budget=8, concurrency=2, min_per_topic=2,
            )
        self.assertEqual(len(enrich_calls), 1)
        self.assertEqual(len(enrich_calls[0]["plan_items"]), 7)

        self.assertEqual(res["status"], "synthesized")
        self.assertEqual(res["uk_date"], EVENING_KEY)
        self.assertEqual(len(res["telegram_chunks"]), 4)
        chunks = res["telegram_chunks"]
        self.assertIn("【全球头条】晚报 · 2026-12-07</b> (1/4)", chunks[0])
        self.assertIn("【美英欧中政治】晚报 · 2026-12-07</b> (2/4)", chunks[1])
        self.assertIn("【金融与宏观】晚报 · 2026-12-07</b> (3/4)", chunks[2])
        self.assertIn("【AI 与互联网】晚报 · 2026-12-07</b> (4/4)", chunks[3])
        joined = "\n".join(chunks)
        for code in ("E1", "E2", "E3", "E4"):
            self.assertIn(f"[{code}]", joined)
        self.assertIn("参考链接：", joined)
        self.assertIn("回复 /ask E1", joined)
        self.assertIn("早报追踪升级", joined)
        self.assertIn("GitHub 前沿项目", joined)
        self.assertNotIn("<b> 细节", joined)
        self.assertIn("&lt;b&gt; 细节", joined)

        self.assertEqual(story_repo.run_lookups, [MORNING_KEY])
        saved = story_repo.replace_calls[-1]
        self.assertEqual(saved["run_key"], EVENING_KEY)
        self.assertEqual(saved["edition"], "evening")
        self.assertEqual([s["story_code"] for s in saved["stories"]], [f"E{i}" for i in range(1, 8)])

        commit = digest_repo.commits[-1]
        self.assertEqual(commit["uk_date"], EVENING_KEY)
        self.assertIs(commit["claim_entries"], True)
        self.assertEqual(commit["entry_ids"], [1, 2, 3, 4, 5, 6, 7, 8])
        self.assertIn("## 全球头条 (`headlines`)", res["digest_markdown"])
        self.assertIn("## AI 与互联网 (`tech_ai`)", res["digest_markdown"])

    async def test_evening_single_story_failure_degrades_without_dropping_stories(self) -> None:
        plan = EveningSelectionPlan(stories=[
            EveningStoryPlanItem(topic="headlines", headline_hint="头条故事", entry_ids=[1]),
            EveningStoryPlanItem(topic="finance", headline_hint="金融故事", entry_ids=[5]),
        ])
        dossier_calls = {"n": 0}

        def dossier(_sys: str, _usr: str) -> EveningStoryDossier:
            dossier_calls["n"] += 1
            if dossier_calls["n"] == 1:
                raise SchemaValidationError("dossier schema bad")
            return EveningStoryDossier(
                headline="成功的深度稿", verified_facts="可核实事实",
                perspectives="多方立场", community_and_experts="社区反馈",
            )

        llm = ScriptedLLM({"digest_select": plan, "digest_dossier": dossier})
        digest_repo = FakeDigestRepo()
        with tempfile.TemporaryDirectory() as tmp, patch(
            "src.pipeline.digest_synthesizer.enrich_evening_stories", new=_fake_enrichment
        ):
            res = await run_daily_digest(
                llm_client=llm, intel_repo=FakeIntelRepo(_by_topic_four()), digest_repo=digest_repo,
                markdown_archive=FakeArchive(Path(tmp)), story_repo=FakeStoryRepo(),
                uk_date="2026-12-07", now_ms=NOW_MS,
            )

        self.assertEqual(res["status"], "synthesized")
        joined = "\n".join(res["telegram_chunks"])
        self.assertIn("[E1]", joined)
        self.assertIn("[E2]", joined)
        self.assertEqual(len(res["telegram_chunks"]), 4)
        self.assertIs(digest_repo.commits[-1]["claim_entries"], True)

    async def test_evening_selection_tops_up_topic_to_minimum(self) -> None:
        by_topic = {
            "headlines": [_entry(1, "headlines"), _entry(2, "headlines")],
            "finance": [_entry(5, "finance"), _entry(6, "finance")],
        }
        plan = EveningSelectionPlan(stories=[
            EveningStoryPlanItem(topic="headlines", headline_hint="头条一", entry_ids=[1]),
            EveningStoryPlanItem(topic="finance", headline_hint="金融一", entry_ids=[5]),
        ])

        def dossier(_sys: str, _usr: str) -> EveningStoryDossier:
            return EveningStoryDossier(
                headline="深度稿", verified_facts="事实", perspectives="立场",
                community_and_experts="社区")

        llm = ScriptedLLM({"digest_select": plan, "digest_dossier": dossier})
        story_repo = FakeStoryRepo()
        with tempfile.TemporaryDirectory() as tmp, patch(
            "src.pipeline.digest_synthesizer.enrich_evening_stories", new=_fake_enrichment
        ):
            res = await run_daily_digest(
                llm_client=llm, intel_repo=FakeIntelRepo(by_topic), digest_repo=FakeDigestRepo(),
                markdown_archive=FakeArchive(Path(tmp)), story_repo=story_repo,
                uk_date="2026-12-07", now_ms=NOW_MS,
                min_per_topic=2, max_per_topic=3, max_total_stories=4,
            )
        self.assertEqual(res["status"], "synthesized")
        saved = story_repo.replace_calls[-1]["stories"]
        counts: dict[str, int] = {}
        for story in saved:
            counts[story["topic"]] = counts.get(story["topic"], 0) + 1
        self.assertGreaterEqual(counts["headlines"], 2)
        self.assertGreaterEqual(counts["finance"], 2)
        self.assertLessEqual(len(saved), 4)
        self.assertEqual([s["story_code"] for s in saved], ["E1", "E2", "E3", "E4"])

    async def test_evening_full_pm_key_is_not_double_appended(self) -> None:
        plan = EveningSelectionPlan(stories=[
            EveningStoryPlanItem(topic="headlines", headline_hint="头条", entry_ids=[1]),
        ])

        def dossier(_sys: str, _usr: str) -> EveningStoryDossier:
            return EveningStoryDossier(
                headline="稿", verified_facts="事实", perspectives="立场", community_and_experts="")

        llm = ScriptedLLM({"digest_select": plan, "digest_dossier": dossier})
        digest_repo, story_repo = FakeDigestRepo(), FakeStoryRepo()
        with tempfile.TemporaryDirectory() as tmp, patch(
            "src.pipeline.digest_synthesizer.enrich_evening_stories", new=_fake_enrichment
        ):
            res = await run_daily_digest(
                llm_client=llm, intel_repo=FakeIntelRepo({"headlines": [_entry(1, "headlines")]}),
                digest_repo=digest_repo, markdown_archive=FakeArchive(Path(tmp)),
                story_repo=story_repo, uk_date=EVENING_KEY, now_ms=NOW_MS,
            )
        self.assertEqual(res["uk_date"], EVENING_KEY)
        self.assertTrue(res["archive_path"].endswith(f"{EVENING_KEY}.md"))
        self.assertEqual(digest_repo.commits[-1]["uk_date"], EVENING_KEY)
        self.assertEqual(story_repo.replace_calls[-1]["run_key"], EVENING_KEY)
        self.assertIn("2026-12-07", llm.calls[0]["user_prompt"])
        self.assertNotIn("2026-12-07-pm", llm.calls[0]["user_prompt"])

    async def test_legacy_plain_date_digest_resumes_without_llm(self) -> None:
        digest_repo = FakeDigestRepo()
        digest_repo.digests["2026-12-06"] = {
            "uk_date": "2026-12-06", "status": "SYNTHESIZED", "item_count": 3,
            "digest_markdown": "# legacy", "archive_path": "legacy.md",
            "telegram_chunks_json": json.dumps(["legacy-chunk"]), "sent_chunks": 0,
        }
        llm = ScriptedLLM({})
        with tempfile.TemporaryDirectory() as tmp:
            res = await run_daily_digest(
                llm_client=llm, intel_repo=FakeIntelRepo({"headlines": [_entry(1, "headlines")]}),
                digest_repo=digest_repo, markdown_archive=FakeArchive(Path(tmp)),
                uk_date="2026-12-06", now_ms=NOW_MS,
            )
        self.assertEqual(res["status"], "synthesized_pending_send")
        self.assertEqual(res["uk_date"], "2026-12-06")
        self.assertEqual(res["telegram_chunks"], ["legacy-chunk"])
        self.assertEqual(llm.calls, [])
        self.assertEqual(digest_repo.commits, [])

        # A SENT legacy row is ignored so a fresh -pm digest can be synthesized.
        digest_repo.digests["2026-12-06"]["status"] = "SENT"
        plan = EveningSelectionPlan(stories=[
            EveningStoryPlanItem(topic="headlines", headline_hint="新稿", entry_ids=[1]),
        ])

        def dossier(_sys: str, _usr: str) -> EveningStoryDossier:
            return EveningStoryDossier(
                headline="新稿", verified_facts="事实", perspectives="立场", community_and_experts="")

        fresh_llm = ScriptedLLM({"digest_select": plan, "digest_dossier": dossier})
        with tempfile.TemporaryDirectory() as tmp, patch(
            "src.pipeline.digest_synthesizer.enrich_evening_stories", new=_fake_enrichment
        ):
            fresh = await run_daily_digest(
                llm_client=fresh_llm, intel_repo=FakeIntelRepo({"headlines": [_entry(1, "headlines")]}),
                digest_repo=digest_repo, markdown_archive=FakeArchive(Path(tmp)),
                uk_date="2026-12-06", now_ms=NOW_MS,
            )
        self.assertEqual(fresh["uk_date"], "2026-12-06-pm")
        self.assertEqual(digest_repo.commits[-1]["uk_date"], "2026-12-06-pm")

    async def test_morning_full_am_key_is_not_double_appended(self) -> None:
        def section(_sys: str, user: str) -> MorningSectionSummary:
            topic = _topic_from_prompt(user)
            return MorningSectionSummary(
                topic=topic, overview="隔夜概览",
                items=[MorningItem(story_code="M1", topic=topic, headline="头条", brief="事实")],
            )

        llm = ScriptedLLM({
            "morning_plan": MorningPlan(stories=[MorningPlanItem(
                topic="headlines", entry_ids=[1], headline_hint="头条")]),
            "morning_brief": section,
        })
        story_repo = FakeStoryRepo()
        with tempfile.TemporaryDirectory() as tmp:
            archive = FakeArchive(Path(tmp))
            res = await run_morning_brief(
                llm_client=llm, intel_repo=FakeIntelRepo({"headlines": [_entry(1, "headlines")]}),
                digest_repo=FakeDigestRepo(), story_repo=story_repo, markdown_archive=archive,
                uk_date=MORNING_KEY, now_ms=NOW_MS,
            )
        self.assertEqual(res["uk_date"], MORNING_KEY)
        self.assertTrue(res["archive_path"].endswith(f"{MORNING_KEY}.md"))
        self.assertIn(MORNING_KEY, archive.daily)
        self.assertEqual(story_repo.replace_calls[-1]["run_key"], MORNING_KEY)
        self.assertIn("2026-12-07", llm.calls[0]["user_prompt"])
        self.assertNotIn(MORNING_KEY, llm.calls[0]["user_prompt"])

    def test_story_links_round_robin_keeps_community_and_expert(self) -> None:
        local = [_entry(1, "headlines"), _entry(2, "headlines", url="https://news.example.com/two")]
        enriched = {
            "facts_web": [{"url": "https://wire.example/f1"}, {"url": "https://wire.example/f2"}],
            "community_web": [{"url": "https://reddit.example/c1"}],
            "expert_web": [{"url": "https://expert.example/e1"}],
        }
        links = _story_links(local, enriched, max_links=4)
        labels = [label for label, _ in links]
        self.assertLessEqual(len(links), 4)
        self.assertEqual(labels, ["原文1", "核实1", "讨论1", "观点1"])

        only_primary = _story_links(local, {"facts_web": enriched["facts_web"]}, max_links=4)
        self.assertEqual([label for label, _ in only_primary], ["原文1", "核实1", "原文2", "核实2"])

    def test_briefing_prompts_pure_english_community_and_expert_only_wording(self) -> None:
        _sys, selection_user = build_evening_selection_prompts(
            uk_date="2026-12-07", by_topic=_by_topic_four(), morning_stories=[], now_ms=NOW_MS)
        self.assertIn("3-6", selection_user)
        self.assertIn("pure-English", selection_user)
        self.assertIn("no Chinese characters", selection_user)
        self.assertIn("<= 12 words", selection_user)

        _sys2, dossier_user = build_story_dossier_prompts(
            uk_date="2026-12-07",
            plan_item=EveningStoryPlanItem(topic="headlines", headline_hint="x", entry_ids=[1]),
            local_entries=[], enriched={}, now_ms=NOW_MS)
        self.assertIn("暂无显著社区讨论，以下为分析师/专栏观点：", dossier_user)
        self.assertIn("暂无显著社区讨论或独立分析师评论。", dossier_user)

    async def test_evening_persists_queries_and_enrichment_telemetry(self) -> None:
        plan = EveningSelectionPlan(stories=[
            EveningStoryPlanItem(
                topic="headlines", headline_hint="Fed 降息", entry_ids=[1],
                fact_query="Fed rate cut Powell", community_query="Fed rate cut Powell inflation",
                expert_query="Fed analyst view"),
        ])

        def dossier(_sys: str, _usr: str) -> EveningStoryDossier:
            return EveningStoryDossier(
                headline="深度稿", verified_facts="事实", perspectives="立场",
                community_and_experts="暂无显著社区讨论，以下为分析师/专栏观点：观点。")

        async def fake_enrichment(**_kwargs: Any) -> tuple[
            dict[int, dict[str, list[dict[str, Any]]]], dict[str, Any]
        ]:
            buckets = {0: {
                "facts_web": [{"url": "https://wire.example/f1"}],
                "community_web": [{"url": "https://reddit.example/c1"}],
                "expert_web": [{"url": "https://expert.example/e1"}],
            }}
            stats = {
                "calls_attempted": 3, "calls_succeeded": 3, "budget_capped": 0,
                "per_story": {0: {
                    "facts_hits": 1, "community_tavily_hits": 1, "community_hn_hits": 0,
                    "expert_hits": 1, "community_fallback_used": False,
                }},
            }
            return buckets, stats

        llm = ScriptedLLM({"digest_select": plan, "digest_dossier": dossier})
        story_repo = FakeStoryRepo()
        with tempfile.TemporaryDirectory() as tmp, patch(
            "src.pipeline.digest_synthesizer.enrich_evening_stories", new=fake_enrichment
        ):
            res = await run_daily_digest(
                llm_client=llm,
                intel_repo=FakeIntelRepo({"headlines": [_entry(1, "headlines")]}),
                digest_repo=FakeDigestRepo(), markdown_archive=FakeArchive(Path(tmp)),
                story_repo=story_repo, uk_date="2026-12-07", now_ms=NOW_MS,
                min_per_topic=1, max_per_topic=1, max_total_stories=1,
            )
        self.assertEqual(res["status"], "synthesized")
        story = story_repo.replace_calls[-1]["stories"][0]
        self.assertEqual(story["fact_query"], "Fed rate cut Powell")
        self.assertEqual(story["community_query"], "Fed rate cut Powell inflation")
        self.assertEqual(story["expert_query"], "Fed analyst view")
        self.assertEqual(story["enrichment_stats"]["community_tavily_hits"], 1)
        self.assertEqual([label for label, _ in story["links"]], ["原文1", "核实1", "讨论1", "观点1"])

    async def test_weekly_review_keeps_full_summary_beyond_2200_chars(self) -> None:
        weekly_entries = [_entry(31, "finance", headline="周度宏观")]
        stories = [{
            "story_code": "E2", "topic": "finance", "uk_date": "2026-12-03",
            "headline": "Weekly Story A", "facts_text": "周一线索，周中反转。",
            "perspectives_text": "两方立场", "community_text": "社区讨论",
            "storyline_key": "weekly-a", "entry_ids": [31],
        }]
        long_summary = (
            "开篇：本周主线清晰。\n\n"
            + "细节复盘。" * 2000
            + "\n\nTAIL-MARKER-END"
        )
        self.assertGreater(len(long_summary), 2200)
        result = WeeklyMetaResult(
            headline="本周主线：AI 资本开支与央行路径",
            trajectories=[WeeklyTrajectoryItem(
                storyline_key="weekly-a", topic="finance", title="AI 资本开支加速",
                timeline_zh="周一提速，周三回调，周五再创新高。",
                current_state_zh="市场仍在消化指引。", watch_next_zh="关注下周订单数据。",
            )],
            narrative_shifts=["从供给约束转向需求验证"],
            recurring_signals=["NVDA 反复领涨"],
            source_quality_notes=["Reuters 最快，社交噪音偏高"],
            summary_markdown=long_summary,
        )
        llm = ScriptedLLM({"weekly_meta": result})
        digest_repo = FakeDigestRepo()
        story_repo = FakeStoryRepo(recent=stories)

        with tempfile.TemporaryDirectory() as tmp:
            archive = FakeArchive(Path(tmp))
            res = await run_weekly_meta(
                llm_client=llm, intel_repo=FakeIntelRepo({}, weekly=weekly_entries),
                digest_repo=digest_repo, markdown_archive=archive, story_repo=story_repo,
                week_key="2026-W49", now_ms=NOW_MS,
            )
            self.assertIn("2026-W49", archive.weekly)

        self.assertEqual(res["status"], "synthesized")
        self.assertGreaterEqual(len(res["telegram_chunks"]), 2)
        joined = "".join(res["telegram_chunks"])
        self.assertIn("TAIL-MARKER-END", joined)
        self.assertNotIn("完整内容见归档", joined)
        self.assertIn("本周核心主线走势", joined)
        self.assertIn("趋势变化与反复信号", joined)
        self.assertIn("深度复盘", joined)

        self.assertEqual(story_repo.recent_calls[-1]["edition"], "evening")
        self.assertEqual(story_repo.recent_calls[-1]["limit"], 100)
        self.assertEqual(story_repo.recent_calls[-1]["tier"], "deep")
        self.assertIn("Weekly Story A", llm.calls[-1]["user_prompt"])
        saved = digest_repo.weekly["2026-W49"]
        self.assertGreaterEqual(json.dumps(saved["telegram_chunks"], ensure_ascii=False).count("TAIL-MARKER-END"), 1)


if __name__ == "__main__":
    unittest.main()
