"""Reading, asking and finding without knowing any command."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx

from src.bot.commands import BotCommands
from src.bot.conversation import Conversation
from src.bot.handlers import BotHandler
from src.bot.replies import Button, RequestContext, reply_markup
from src.bot.telegram_client import TelegramClient
from src.common.schemas import IntelExtractionResult, QaAnswerResult
from src.common.story_ref import parse_story_ref, resolve_reply
from src.common.time_utils import ms_to_uk_date, now_utc_ms
from src.engine.query_service import QueryService
from src.pipeline.qa_followup import StandaloneQuestion
from src.storage.db.core import IntelDatabase
from src.storage.db.digest_repo import DigestRepo
from src.storage.db.entity_repo import EntityRepo
from src.storage.db.intel_repo import IntelRepo
from src.storage.db.raw_repo import RawRepo
from src.storage.db.state_repo import StateRepo
from src.storage.db.story_repo import StoryRepo

NOW = 1_798_200_000_000  # 25 December 2026, 12:00 UTC


class StoryRefTest(unittest.TestCase):
    def test_references(self) -> None:
        cases = {
            "E6": ("E6", None, ""),
            "e6 影响谁": ("E6", None, "影响谁"),
            "E6，影响谁": ("E6", None, "影响谁"),
            "12-18 晚 E6 影响谁": ("E6", "2026-12-18", "影响谁"),
            "12月18日晚报 E6": ("E6", "2026-12-18", ""),
            "2026-12-18 E6 影响谁": ("E6", "2026-12-18", "影响谁"),
            "2026-12-18-pm:E6": ("E6", "2026-12-18", ""),
            "昨晚 E3 后来呢": ("E3", "2026-12-24", "后来呢"),
            "昨天早报的 M2": ("M2", "2026-12-24", ""),
        }
        for text, expected in cases.items():
            with self.subTest(text):
                ref = parse_story_ref(text, NOW)
                assert ref is not None
                self.assertEqual((ref.code, ref.date, ref.question), expected)

    def test_ordinary_questions(self) -> None:
        for text in ("M4 芯片性能如何", "苹果 M4 性能", "英伟达怎么了", "GE6 发动机", "E6芯片", "上周 E6 怎么样"):
            with self.subTest(text):
                self.assertIsNone(parse_story_ref(text, NOW))

    def test_reply_takes_its_subject_from_the_message(self) -> None:
        detail = "晚报 2026-12-18 · E6\n\n标题"
        issue = "Intel Hub 深度晚报 · 2026-12-18 (20:00 UK)\n[E1] 标题"
        self.assertEqual(resolve_reply("影响谁", detail, NOW), "2026-12-18 E6 影响谁")
        self.assertEqual(resolve_reply("E1 影响谁", issue, NOW), "2026-12-18 E1 影响谁")
        self.assertEqual(resolve_reply("影响谁", "某个回答", NOW), "影响谁")


class ConversationTest(unittest.IsolatedAsyncioTestCase):
    async def test_expiry_and_new_topic(self) -> None:
        talk = Conversation()
        turn = await talk.add("问", "答", now_ms=NOW)
        self.assertEqual(await talk.history(now_ms=NOW + 60_000), [("问", "答")])
        self.assertEqual(await talk.history(now_ms=NOW + 31 * 60_000), [])
        await talk.clear()
        self.assertEqual(await talk.history(now_ms=NOW), [])
        self.assertEqual(await talk.question(turn), "问")
        await talk.add("新", "答", now_ms=NOW + 1)
        self.assertEqual(await talk.history(now_ms=NOW + 1), [("新", "答")])


class FakeModel:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def complete_json(self, *, schema_cls: Any, user_prompt: str, **_: Any) -> Any:
        self.prompts.append(user_prompt)
        if schema_cls is StandaloneQuestion:
            return StandaloneQuestion(question="英伟达股价怎么样")
        return QaAnswerResult(answer_zh="回答正文")


class FakeLimiter:
    async def get_quota_snapshot(self) -> dict[str, Any]:
        return {"reserved_remaining_requests": 99, "reserved_remaining_tokens": 99_999, "cooldown_remaining_sec": 0}


class FakeWeb:
    enabled = True

    def __init__(self) -> None:
        self.queries: list[str] = []

    async def search(self, query: str, **_: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        self.queries.append(query)
        return [{"title": "网页", "url": "https://example.com/w", "content": "内容"}], {"enabled": True, "status": "error"}


class BotCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = IntelDatabase(Path(self._tmp.name) / "hub.db")
        await self.db.init()
        self.addAsyncCleanup(self.db.close)
        self.stories = StoryRepo(self.db)
        self.digests = DigestRepo(self.db)
        self.raw, self.intel = RawRepo(self.db), IntelRepo(self.db)
        self.query = QueryService(self.intel, EntityRepo(self.db), self.digests, story_repo=self.stories)
        self.model, self.web = FakeModel(), FakeWeb()
        self.commands = self.make_commands()

    def make_commands(self) -> BotCommands:
        return BotCommands(
            collector_manager=None, query_service=self.query, raw_repo=self.raw, digest_repo=self.digests,
            rate_limiter=FakeLimiter(), llm_client=self.model, db=self.db, web_search=self.web,
            qa_web_mode="auto", state=StateRepo(self.db))

    async def add_entries(self, count: int, title: str = "英伟达发布新芯片") -> list[int]:
        ids = []
        for number in range(count):
            published = now_utc_ms() - (number + 1) * 60_000
            raw_id, _, _ = await self.raw.insert_raw_if_new(
                source_type="rss", source_id="wire", external_id=f"{title}{number}",
                url=f"https://example.com/{number}", canonical_url_hash=f"{title}{number}", content_hash=f"{title}{number}",
                title=f"{title}{number}", author=None, topic_hint="tech_ai", published_at_ms=published,
                published_at_estimated=False, ingested_at_ms=published, raw_text="正文")
            ids.append(await self.intel.insert_extraction(
                raw_item_id=raw_id, extraction=IntelExtractionResult(
                    title_zh=f"{title} {number}", summary_zh="摘要内容", topic="tech_ai", importance_score=7,
                    stance="INFO", key_claims=["要点一"]),
                entities=[], model_name="m", prompt_version="v", published_at_ms=published,
                extracted_at_ms=published))
        return ids

    async def add_issue(self, day: str, edition: str, codes: list[str]) -> None:
        await self.stories.replace_run_stories(
            f"{day}-{'am' if edition == 'morning' else 'pm'}", day, edition,
            [{"story_code": code, "topic": "finance", "headline": f"{day} {code} 标题 <b>", "entry_ids": [],
              "facts_text": "事实 [#12]", "perspectives_text": "甲方说法",
              "web_sources": [{"url": "https://example.com/s", "title": "来源"}]} for code in codes])


class BrowseTest(BotCase):
    async def test_today_lists_the_latest_day_with_working_buttons(self) -> None:
        self.assertIn("还没有简报", (await self.commands.dispatch("/today"))[0])
        await self.add_issue("2026-12-17", "evening", ["E1"])
        await self.add_issue("2026-12-18", "morning", ["M1"])
        await self.add_issue("2026-12-18", "evening", ["E2", "E1"])
        plan = await self.commands.dispatch_plan("/today")
        self.assertLess(plan.chunks[0].index("晚报"), plan.chunks[0].index("早报"))
        self.assertNotIn("2026-12-17", plan.chunks[0])
        self.assertEqual([button.label for button in plan.buttons[0]], ["E1", "E2", "M1"])

        # An older issue's button keeps opening the older story after a newer issue exists.
        await self.add_issue("2026-12-19", "evening", ["E1"])
        detail = await self.commands.dispatch_plan(plan.buttons[0][0].command)
        self.assertIn("晚报 2026-12-18 · E1", detail.chunks[0])
        self.assertIn("2026-12-18 E1 标题 &lt;b&gt;", detail.chunks[0])
        self.assertIn("<blockquote expandable>甲方说法</blockquote>", detail.chunks[0])
        self.assertNotIn("[#12]", detail.chunks[0])
        self.assertEqual(detail.buttons[0][0].command, "/ask 2026-12-18 E1")
        self.assertIn("没有这个主题", (await self.commands.dispatch("/today politics"))[0])

    async def test_find_pages_filters_and_opens_an_entry(self) -> None:
        await self.add_entries(8)
        first = await self.commands.dispatch_plan("/find 英伟达")
        self.assertIn("共 8 条", first.chunks[0])
        self.assertTrue(first.in_place)
        forward = first.buttons[1][0]
        self.assertEqual(forward, Button("下一页 ›", "/find p2 英伟达"))
        second = await self.commands.dispatch_plan(forward.command)
        self.assertIn("7. ", second.chunks[0])
        self.assertEqual(second.buttons[1][0].command, "/find p1 英伟达")
        entry = await self.commands.dispatch_plan(first.buttons[0][0].command)
        self.assertIn("要点一", entry.chunks[0])
        self.assertIn("没有找到", (await self.commands.dispatch("/find finance 英伟达"))[0])
        today = ms_to_uk_date(now_utc_ms() - 60_000)
        self.assertIn("共", (await self.commands.dispatch(f"/find {today} 英伟达"))[0])
        self.assertIn("没有找到", (await self.commands.dispatch("/find 2020-01-01 英伟达"))[0])

    async def test_long_keywords_say_why_paging_is_missing(self) -> None:
        title = "全球主要经济体央行同步宣布大幅调整基准利率政策"
        await self.add_entries(8, title)
        plan = await self.commands.dispatch_plan(f"/find {title}")
        self.assertIn("无法翻页", plan.chunks[0])

    def test_oversized_buttons_are_left_out(self) -> None:
        markup = reply_markup([[Button("a", "/find " + "长" * 30)], [Button("b", "/today")]])
        self.assertEqual(markup, {"inline_keyboard": [[{"text": "b", "callback_data": "/today"}]]})


class AskTest(BotCase):
    async def test_plain_text_is_a_question_and_a_follow_up_keeps_the_subject(self) -> None:
        await self.add_entries(4)
        self.assertTrue(self.commands.is_slow("英伟达怎么了"))
        first = await self.commands.dispatch_plan("英伟达怎么了")
        self.assertEqual(len(self.model.prompts), 1)
        self.assertEqual([button.label for button in first.buttons[0]], ["联网再查", "换个话题"])

        # The conversation survives a restart.
        self.commands = self.make_commands()
        await self.commands.dispatch("那股价呢")
        self.assertIn("回答正文", self.model.prompts[1])
        self.assertIn("Question: 英伟达股价怎么样", self.model.prompts[2])

        await self.commands.dispatch("/new")
        await self.commands.dispatch("英伟达怎么了")
        self.assertEqual(len(self.model.prompts), 4)

        self.assertEqual(self.web.queries, [])
        await self.commands.dispatch(first.buttons[0][0].command)
        self.assertEqual(self.web.queries, ["英伟达怎么了"])
        self.assertIn("不在记录里", (await self.commands.dispatch("/web 1"))[0])

    async def test_reply_and_dated_reference_reach_the_right_issue(self) -> None:
        await self.add_issue("2026-12-17", "evening", ["E1"])
        await self.add_issue("2026-12-18", "evening", ["E1"])
        detail = (await self.commands.dispatch("/story 2026-12-17 E1"))[0]
        await self.commands.dispatch_plan("影响谁", RequestContext(replied_to=detail))
        self.assertIn("2026-12-17 E1", self.model.prompts[-1])
        await self.commands.dispatch("E1 影响谁")
        self.assertIn("2026-12-18 E1", self.model.prompts[-1])
        self.assertIn("未找到编号 2026-12-17 E9", (await self.commands.dispatch("2026-12-17 E9 影响谁"))[0])


class ButtonPressTest(BotCase):
    async def test_press_is_authorized_acknowledged_and_edits_in_place(self) -> None:
        await self.add_entries(8)
        calls: list[tuple[str, dict[str, Any]]] = []

        def _serve(request: httpx.Request) -> httpx.Response:
            calls.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})

        telegram = TelegramClient("token", transport=httpx.MockTransport(_serve))
        self.addAsyncCleanup(telegram.close)
        bot = BotHandler(telegram_client=telegram, commands=self.commands, allowed_chat_id=42)

        def _press(sender: int) -> dict[str, Any]:
            return {"update_id": 1, "callback_query": {
                "id": "press", "from": {"id": sender}, "data": "/find p2 英伟达",
                "message": {"message_id": 9, "chat": {"id": 42}, "text": "旧"}}}

        await bot._accept_update(_press(7))
        self.assertEqual(calls, [])
        await bot._accept_update(_press(42))
        self.assertEqual([method for method, _ in calls], ["answerCallbackQuery", "editMessageText"])
        self.assertEqual(calls[1][1]["message_id"], 9)
        self.assertIn("inline_keyboard", calls[1][1]["reply_markup"])


if __name__ == "__main__":
    unittest.main()
