"""0.9.0: follows, mutes and ratings shape briefings by fixed rules; alerts stay rare."""

from __future__ import annotations

import unittest
from typing import Any
from unittest.mock import AsyncMock

from src.bot.preference_commands import ALERTS_KEY, PreferenceCommands, story_actions
from src.breaking_alerts import BreakingAlerts, is_quiet
from src.common.schemas import IntelExtractionResult, NormalizedEntity
from src.common.time_utils import uk_local_ms
from src.engine.preferences import (
    VOTE_FADE_MS, PersonalizedIntelRepo, ReaderProfile, is_muted, load_profile, overlooked,
)
from src.engine.query_service import QueryService
from src.pipeline.briefing_packing import reader_rules
from src.pipeline.evidence import follow_note, review_story
from src.pipeline.telegram_index import render_concise_telegram_chunks
from src.storage.db.core import IntelDatabase
from src.storage.db.digest_repo import DigestRepo
from src.storage.db.event_repo import EventRepo
from src.storage.db.intel_repo import IntelRepo
from src.storage.db.preference_repo import PreferenceRepo
from src.storage.db.raw_repo import RawRepo
from src.storage.db.state_repo import StateRepo
from src.storage.db.story_repo import StoryRepo

NOON = uk_local_ms("2026-12-25", 12, 0)
DAY = 86_400_000


def _row(entry_id: int, score: int = 7, *, topic: str = "finance", entity: str = "", title: str = "标题") -> dict[str, Any]:
    entities = [{"canonical_id": entity, "display_name": entity}] if entity else []
    return {
        "id": entry_id, "importance_score": score, "topic": topic, "entities": entities, "title_zh": title,
        "source_id": "wire", "published_at_ms": NOON - entry_id}


def _pref(kind: str, target: str, label: str = "", target_type: str = "term") -> dict[str, Any]:
    return {"kind": kind, "target_type": target_type, "target": target, "label": label or target}


class ProfileTest(unittest.TestCase):
    def test_follow_adds_two_points_and_says_why(self) -> None:
        profile = ReaderProfile([_pref("follow", "NVDA", "英伟达")], [], NOON)
        by_entity = profile.judge(_row(1, entity="NVDA"))
        by_title = profile.judge(_row(2, title="英伟达发布新芯片"))
        self.assertEqual((by_entity["rank_score"], by_entity["followed"]), (9.0, "英伟达"))
        self.assertEqual(by_title["followed"], "英伟达")
        self.assertEqual(profile.judge(_row(3))["followed"], "")

    def test_latin_names_match_whole_words(self) -> None:
        profile = ReaderProfile([_pref("follow", "ARM")], [], NOON)
        self.assertEqual(profile.judge(_row(1, title="Farm prices rise"))["followed"], "")
        self.assertEqual(profile.judge(_row(1, title="软银减持Arm股份"))["followed"], "ARM")

    def test_ratings_are_capped_and_fade(self) -> None:
        vote = {"vote": 1, "entities": ["NVDA"], "sources": [], "topic": "tech_ai", "created_at_ms": NOON}
        row = _row(1, entity="NVDA")
        self.assertEqual(ReaderProfile([], [vote] * 9, NOON).judge(row)["rank_score"], 8.0)
        self.assertEqual(ReaderProfile([], [{**vote, "vote": -1}] * 9, NOON).judge(row)["rank_score"], 6.0)
        half = ReaderProfile([], [vote], NOON + VOTE_FADE_MS // 2).judge(row)["rank_score"]
        self.assertAlmostEqual(half, 7.25)
        self.assertEqual(ReaderProfile([], [vote], NOON + VOTE_FADE_MS).judge(row)["rank_score"], 7.0)

    def test_a_followed_name_survives_a_muted_section(self) -> None:
        mute = _pref("mute", "finance", target_type="topic")
        follow = _pref("follow", "NVDA")
        self.assertFalse(ReaderProfile([mute, follow], [], NOON).judge(_row(1, entity="NVDA"))["muted"])
        self.assertTrue(ReaderProfile([mute], [], NOON).judge(_row(1, entity="NVDA"))["muted"])
        both = ReaderProfile([_pref("mute", "TSLA"), follow], [], NOON)
        self.assertTrue(both.judge({**_row(1, title="TSLA"), "entities": [{"canonical_id": "NVDA"}]})["muted"])

    def test_three_unfollowed_stories_are_kept(self) -> None:
        profile = ReaderProfile([_pref("follow", "NVDA")], [], NOON)
        rows = [profile.judge(_row(n, 8, entity="NVDA")) for n in range(1, 5)]
        rows += [profile.judge(_row(n, score)) for n, score in ((5, 9), (6, 8), (7, 8), (8, 7))]
        by_topic = {"finance": rows}
        self.assertEqual([row["id"] for row in overlooked(by_topic, [[1], [2], [3]])], [5, 6, 7])
        self.assertEqual([row["id"] for row in overlooked(by_topic, [[1], [5], [6]])], [7])
        plain = {"finance": [ReaderProfile([], [], NOON).judge(_row(5, 9))]}
        self.assertEqual(overlooked(plain, [[1]]), [])

    def test_prompt_never_names_what_the_reader_follows(self) -> None:
        row = ReaderProfile([_pref("follow", "NVDA", "英伟达")], [], NOON).judge(_row(1, entity="NVDA"))
        rules = reader_rules({"finance": [row]})
        self.assertIn("reader_follows", rules)
        self.assertNotIn("英伟达", rules)
        self.assertEqual(reader_rules({"finance": [_row(1)]}), "")


class DatabaseCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.db = IntelDatabase(":memory:")
        await self.db.init()
        self.addAsyncCleanup(self.db.close)
        self.raw, self.intel, self.events = RawRepo(self.db), IntelRepo(self.db), EventRepo(self.db)
        self.preferences, self.state = PreferenceRepo(self.db), StateRepo(self.db)

    async def add(
        self, number: int, *, score: int = 9, topic: str = "headlines", entity: str = "ACME",
        event_id: int | None = None, host: str = "", age_ms: int = 600_000,
    ) -> tuple[int, int]:
        raw_id = await self.raw.insert_raw(
            source_type="rss", source_id=f"s{number}", url=f"https://{host or f'site{number}.com'}/{number}",
            title=f"Title {number}", raw_text=f"Body {number} " * 20, topic_hint=topic,
            published_at_ms=NOON - age_ms, ingested_at_ms=NOON)
        entry_id = await self.intel.insert_extraction(
            raw_item_id=raw_id,
            extraction=IntelExtractionResult(
                topic=topic, importance_score=score, stance="INFO", title_zh=f"大事 {number}",
                summary_zh="首句说明。第二句。", key_claims=[], entities=[]),
            entities=[NormalizedEntity(
                entity_type="COMPANY", canonical_id=entity, display_name=entity, sentiment="INFO", confidence=1.0)],
            model_name="m", prompt_version="v3", published_at_ms=NOON - age_ms, extracted_at_ms=NOON)
        linked = await self.events.link(
            entry_id, event_id, title=f"大事 {number}", topic=topic, published_at_ms=NOON - age_ms)
        return entry_id, linked


class CandidateTest(DatabaseCase):
    async def test_order_and_mute_exception(self) -> None:
        for number, (score, entity) in enumerate(((8, "AAA"), (7, "NVDA"), (8, "TSLA"), (9, "TSLA")), start=1):
            await self.add(number, score=score, topic="finance", entity=entity)
        await self.save("follow", "NVDA")
        await self.save("mute", "TSLA")
        repo = PersonalizedIntelRepo(self.intel, self.preferences)
        rows = (await repo.fetch_unassigned_for_digest(min_score=6, limit_per_topic=3))["finance"]
        self.assertEqual([row["source_id"] for row in rows], ["s4", "s2", "s1"])
        self.assertTrue(is_muted([rows[0]]))
        self.assertFalse(is_muted([rows[0], rows[1]]))
        recent = (await repo.fetch_recent_by_topic(since_ms=0, limit_per_topic=2))["finance"]
        self.assertEqual([row["source_id"] for row in recent], ["s4", "s2"])

    async def save(self, kind: str, target: str, until_ms: int | None = None) -> None:
        await self.preferences.save(
            kind=kind, target_type="term", target=target, label=target, until_ms=until_ms, now_ms=NOON)

    async def test_a_mute_ends_by_itself(self) -> None:
        await self.save("mute", "TSLA", until_ms=NOON + DAY)
        row = _row(1, entity="TSLA")
        self.assertTrue((await load_profile(self.preferences, NOON)).judge(row)["muted"])
        self.assertFalse((await load_profile(self.preferences, NOON + DAY)).judge(row)["muted"])

    async def test_finished_story_carries_the_reason_and_muted_ones_shrink(self) -> None:
        rows = {1: {**_row(1), "followed": "英伟达", "muted": False}, 2: {**_row(2, 9), "followed": "", "muted": True}}
        story = {"story_code": "E1", "topic": "finance", "headline": "甲", "entry_ids": [1], "facts_text": "第一句。第二句。"}
        await review_story(story, keys=("facts_text",), entries_by_id=rows)
        self.assertEqual(follow_note(story), "因为你关注英伟达")
        self.assertEqual(story["facts_text"], "第一句。第二句。")
        text = render_concise_telegram_chunks(edition="evening", target_date="2026-12-25", stories=[story])[0]
        self.assertIn("★ 因为你关注英伟达", text)
        muted = {**story, "entry_ids": [2], "enrichment_stats": {}}
        await review_story(muted, keys=("facts_text",), entries_by_id=rows)
        self.assertEqual(muted["facts_text"], "第一句。")


class CommandTest(DatabaseCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.entry_id, _ = await self.add(1, topic="tech_ai", entity="NVDA")
        stories = StoryRepo(self.db)
        await stories.replace_run_stories("2026-12-25-pm", "2026-12-25", "evening", [{
            "story_code": "E1", "topic": "tech_ai", "headline": "甲", "facts_text": "一。", "entry_ids": [self.entry_id]}])
        self.query = QueryService(self.intel, None, DigestRepo(self.db), story_repo=stories)  # type: ignore[arg-type]
        self.commands = PreferenceCommands(
            self.preferences, self.query, self.state, is_source=lambda name: name == "rss_bbc")

    async def test_follow_mute_and_undo(self) -> None:
        self.assertIn("已关注「英伟达」", (await self.commands.follow("英伟达")).chunks[0])
        await self.commands.follow("AI 与互联网")
        choices = await self.commands.mute("rss_bbc")
        self.assertEqual([button.label for button in choices.buttons[0]], ["7天", "30天", "永久"])
        plan = await self.commands.mute(choices.buttons[0][0].command.removeprefix("/mute "))
        self.assertIn("9 分以上", plan.chunks[0])
        overview = await self.commands.settings("")
        for expected in ("英伟达", "主题 AI 与互联网", "信源 rss_bbc，到"):
            self.assertIn(expected, overview.chunks[0])
        await self.commands.settings(plan.buttons[0][0].command.removeprefix("/settings "))
        self.assertNotIn("rss_bbc", (await self.commands.settings("")).chunks[0])

    async def test_following_a_muted_name_replaces_the_mute(self) -> None:
        await self.commands.mute("永久 英伟达")
        await self.commands.follow("英伟达")
        rows = await self.preferences.list_active(NOON)
        self.assertEqual([row["kind"] for row in rows], ["follow"])

    async def test_rating_remembers_the_subject_and_counts_once(self) -> None:
        for word in ("up", "down"):
            self.assertIn("记下了", (await self.commands.rate(f"{word} 2026-12-25 E1")).chunks[0])
        votes = await self.preferences.list_votes(0)
        self.assertEqual([(vote["vote"], vote["entities"]) for vote in votes], [(-1, ["NVDA"])])
        self.assertIn("没有找到", (await self.commands.rate("up 2026-12-25 E9")).chunks[0])

    async def test_clear_asks_first(self) -> None:
        await self.commands.follow("英伟达")
        self.assertIn("无法恢复", (await self.commands.settings("clear")).chunks[0])
        self.assertIn("英伟达", (await self.commands.settings("")).chunks[0])
        self.assertNotIn("英伟达", (await self.commands.settings("clear yes")).chunks[0])

    async def test_story_buttons(self) -> None:
        story = await self.query.get_story_for_deep_ask("E1", uk_date="2026-12-25")
        assert story is not None
        labels = [button.label for row in story_actions(story) for button in row]
        self.assertEqual(labels, ["有用", "没用", "关注 NVDA", "少看 NVDA"])


class AlertTest(DatabaseCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.telegram = AsyncMock()
        self.telegram.deliver_digest.return_value = True
        self.alerts = BreakingAlerts(
            intel_repo=self.intel, event_repo=self.events, preferences=self.preferences, state=self.state,
            telegram_client=self.telegram, chat_id=1)

    async def add_event(self, number: int, **kwargs: Any) -> None:
        _, event_id = await self.add(number * 10, **kwargs)
        await self.add(number * 10 + 1, event_id=event_id, **kwargs)

    async def test_off_until_switched_on_and_once_per_event(self) -> None:
        await self.add_event(1)
        self.assertEqual(await self.alerts.run(NOON), 0)
        await self.state.set(ALERTS_KEY, "on")
        self.assertEqual(await self.alerts.run(NOON), 1)
        self.assertEqual(await self.alerts.run(NOON + 60_000), 0)
        text = self.telegram.deliver_digest.await_args.kwargs["chunks"][0]
        self.assertIn("2 家独立来源", text)
        self.assertIn("首句说明。", text)

    async def test_rules(self) -> None:
        await self.state.set(ALERTS_KEY, "on")
        await self.add(1)  # one source only
        await self.add_event(2, host="same.com")  # one publisher twice
        await self.add_event(3, score=8)
        await self.add_event(4, topic="finance")  # neither headlines nor followed
        self.assertEqual(await self.alerts.run(NOON), 0)
        await self.preferences.save(
            kind="follow", target_type="topic", target="finance", label="金融", until_ms=None, now_ms=NOON)
        self.assertEqual(await self.alerts.run(NOON), 1)
        self.assertIn("因为你关注金融", self.telegram.deliver_digest.await_args.kwargs["chunks"][0])

    async def test_three_a_day_and_none_at_night(self) -> None:
        await self.state.set(ALERTS_KEY, "on")
        for number in range(1, 6):
            await self.add_event(number)
        self.assertEqual(await self.alerts.run(uk_local_ms("2026-12-25", 23, 0)), 0)
        self.assertEqual(await self.alerts.run(NOON), 3)
        self.assertEqual(await self.alerts.run(NOON + 60_000), 0)
        for clock, quiet in (((22, 29), False), ((22, 30), True), ((7, 29), True), ((7, 30), False)):
            self.assertEqual(is_quiet(uk_local_ms("2026-12-25", *clock)), quiet)

    async def test_a_failed_delivery_stays_due(self) -> None:
        await self.state.set(ALERTS_KEY, "on")
        await self.add_event(1)
        self.telegram.deliver_digest.return_value = False
        self.assertEqual(await self.alerts.run(NOON), 0)
        self.telegram.deliver_digest.return_value = True
        self.assertEqual(await self.alerts.run(NOON), 1)


if __name__ == "__main__":
    unittest.main()
