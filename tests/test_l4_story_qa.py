"""Offline tests for story-code /ask E3|M2 deep-dive and live web fusion (L4)."""

from __future__ import annotations

import unittest
from typing import Any

from src.common.schemas import QaAnswerResult, QaCitation
from src.engine.query_service import QueryService
from src.pipeline.llm_client import TransientLLMError
from src.pipeline.qa_agent import answer_question


def _entry(
    intel_id: int,
    title: str,
    raw_text: str,
    *,
    published_ms: int = 1_796_550_000_000,
    url: str | None = None,
) -> dict[str, Any]:
    return {
        "id": intel_id,
        "title_zh": title,
        "summary_zh": f"{title} 摘要",
        "raw_text": raw_text,
        "raw_title": title,
        "published_at_ms": published_ms,
        "url": url or f"https://news.example.com/local/{intel_id}",
        "stance": "INFO",
        "importance_score": 8,
    }


def _web_meta() -> dict[str, Any]:
    return {
        "enabled": True,
        "status": "ok",
        "used_slot": "tavily-key-1",
        "used_label": "Key#1",
        "keys": [
            {
                "slot": "tavily-key-1",
                "label": "Key#1",
                "used": 1,
                "limit": 1000,
                "exhausted": False,
                "invalid": False,
            }
        ],
        "total_used": 1,
        "total_limit": 1000,
    }


def _web_results() -> list[dict[str, Any]]:
    return [
        {
            "title": "EU tariffs explainer",
            "url": "https://news.example.com/eu-tariffs",
            "content": "欧盟委员会称关税措施基于补贴调查。",
            "published_date": "2026-12-06",
            "score": 0.9,
        }
    ]


class FakeQueryService:
    def __init__(
        self,
        *,
        stories: dict[str, dict[str, Any]] | None = None,
        candidates: list[dict[str, Any]] | None = None,
    ) -> None:
        self.stories = {code.upper(): story for code, story in (stories or {}).items()}
        self.candidates = candidates or []
        self.story_calls: list[tuple[str, str | None]] = []
        self.ask_queries: list[str] = []

    async def get_story_for_deep_ask(
        self, story_code: str, *, uk_date: str | None = None
    ) -> dict[str, Any] | None:
        self.story_calls.append((story_code, uk_date))
        return self.stories.get(story_code.strip().upper())

    async def retrieve_for_ask(self, query: str, top_k: int = 8, *, now_ms: int | None = None) -> list[dict[str, Any]]:
        _ = (top_k, now_ms)
        self.ask_queries.append(query)
        return self.candidates


class FakeRateLimiter:
    def __init__(self) -> None:
        self.calls = 0

    async def get_quota_snapshot(self) -> dict[str, Any]:
        self.calls += 1
        return {
            "reserved_remaining_requests": 50,
            "reserved_remaining_tokens": 100_000,
            "cooldown_remaining_sec": 0,
        }


class FakeWebSearch:
    enabled = True

    def __init__(self, results: list[dict[str, Any]] | None = None) -> None:
        self.results = results if results is not None else _web_results()
        self.calls: list[dict[str, Any]] = []

    async def search(
        self,
        query: str,
        *,
        max_results: int | None = None,
        topic: str = "general",
        days: int | None = None,
        include_domains: Any = None,
        exclude_domains: Any = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        _ = (include_domains, exclude_domains)
        self.calls.append({"query": query, "max_results": max_results, "topic": topic, "days": days})
        return self.results, _web_meta()


class FakeLLM:
    def __init__(self, result: QaAnswerResult | None = None, *, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def complete_json(self, **kwargs: Any) -> QaAnswerResult:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


def _e2_story() -> dict[str, Any]:
    return {
        "id": 2,
        "story_code": "E2",
        "topic": "politics",
        "headline": "欧盟对中国电动车加征关税",
        "facts_text": "欧盟委员会宣布对进口电动车加征反补贴税。",
        "perspectives_text": "欧盟强调本地产业保护，中方称将采取反制。",
        "community_text": "",
        "entry_ids": [21],
        "linked_entries": [
            _entry(21, "欧盟关税细节", "LINKED_RAW_MARKER 欧盟委员会调查认定存在补贴。")
        ],
    }


def _m1_story() -> dict[str, Any]:
    return {
        "id": 1,
        "story_code": "M1",
        "topic": "headlines",
        "headline": "隔夜市场综述",
        "facts_text": "美股隔夜收涨，AI 板块领涨。",
        "perspectives_text": "",
        "community_text": "",
        "entry_ids": [31],
        "linked_entries": [_entry(31, "隔夜市场早报", "MORNING_RAW_MARKER 纳指上涨 1.2%。")],
    }


class StoryAskTests(unittest.IsolatedAsyncioTestCase):
    async def test_story_ask_e2_loads_linked_raw_text_and_one_web_followup(self) -> None:
        query_service = FakeQueryService(stories={"E2": _e2_story()})
        llm = FakeLLM(
            QaAnswerResult(
                answer_zh="欧盟反对的核心是补贴与本地化要求。[#21] 另据报道，关税已进入实施阶段。[W1]",
                citations=[
                    QaCitation(
                        intel_id=21,
                        title_zh="欧盟关税细节",
                        published_at_uk="2026-12-06 12:00 GMT",
                        url="https://news.example.com/local/21",
                    )
                ],
            )
        )
        web = FakeWebSearch()
        limiter = FakeRateLimiter()

        answer, used_llm = await answer_question(
            llm_client=llm,
            query_service=query_service,
            rate_limiter=limiter,
            question="E2 为什么欧盟反对？",
            web_search=web,
        )

        self.assertTrue(used_llm)
        self.assertEqual(query_service.story_calls, [("E2", None)])
        self.assertEqual(len(web.calls), 1)
        self.assertEqual(web.calls[0]["query"], "欧盟对中国电动车加征关税 为什么欧盟反对？")
        self.assertEqual(web.calls[0]["max_results"], 4)
        self.assertEqual(web.calls[0]["topic"], "news")
        self.assertEqual(web.calls[0]["days"], 3)
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(llm.calls[0]["stage"], "qa")
        self.assertEqual(llm.calls[0]["max_tokens"], 30720)
        self.assertIn("LINKED_RAW_MARKER", llm.calls[0]["user_prompt"])
        self.assertIn("为什么欧盟反对", llm.calls[0]["user_prompt"])

        self.assertIn("↳ <code>#21</code>", answer)
        self.assertIn("🌐 <code>[W1]</code>", answer)
        self.assertIn("https://news.example.com/eu-tariffs", answer)
        self.assertIn("Tavily 联网", answer)
        self.assertNotIn("[#21]", answer)

    async def test_story_ask_empty_model_citations_falls_back_to_linked_entries(self) -> None:
        query_service = FakeQueryService(stories={"E2": _e2_story()})
        llm = FakeLLM(
            QaAnswerResult(
                answer_zh="欧盟反对的理由包括补贴与本地化要求。[#21] 实时报道见 [W1]。",
                citations=[],
            )
        )
        web = FakeWebSearch()

        answer, used_llm = await answer_question(
            llm_client=llm,
            query_service=query_service,
            rate_limiter=FakeRateLimiter(),
            question="E2 为什么欧盟反对？",
            web_search=web,
        )

        self.assertTrue(used_llm)
        self.assertIn("↳ <code>#21</code>", answer)
        self.assertIn("欧盟关税细节", answer)
        self.assertIn("🌐 <code>[W1]</code>", answer)
        self.assertIn("Tavily 联网", answer)

    async def test_lowercase_m1_resolves_morning_story_cleanly(self) -> None:
        query_service = FakeQueryService(stories={"M1": _m1_story()})
        llm = FakeLLM(
            QaAnswerResult(
                answer_zh="早报 M1 的核心是隔夜美股收涨。[#31]",
                citations=[
                    QaCitation(
                        intel_id=31,
                        title_zh="隔夜市场早报",
                        published_at_uk="2026-12-06 07:15 GMT",
                        url="https://news.example.com/local/31",
                    )
                ],
            )
        )
        web = FakeWebSearch(results=[])

        answer, used_llm = await answer_question(
            llm_client=llm,
            query_service=query_service,
            rate_limiter=FakeRateLimiter(),
            question="m1",
            web_search=web,
        )

        self.assertTrue(used_llm)
        self.assertEqual(query_service.story_calls, [("m1", None)])
        self.assertEqual(len(web.calls), 1)
        self.assertEqual(web.calls[0]["query"], "隔夜市场综述 latest updates")
        self.assertIn("最新进展与关键背景", llm.calls[0]["user_prompt"])
        self.assertIn("MORNING_RAW_MARKER", llm.calls[0]["user_prompt"])
        self.assertIn("↳ <code>#31</code>", answer)

    async def test_missing_story_code_returns_hint_without_llm_or_tavily(self) -> None:
        query_service = FakeQueryService()
        llm = FakeLLM(error=AssertionError("LLM must not be called"))
        web = FakeWebSearch()
        limiter = FakeRateLimiter()

        answer, used_llm = await answer_question(
            llm_client=llm,
            query_service=query_service,
            rate_limiter=limiter,
            question="E99",
            web_search=web,
        )

        self.assertFalse(used_llm)
        self.assertIn("未找到编号 E99", answer)
        self.assertIn("/digest am|pm", answer)
        self.assertEqual(llm.calls, [])
        self.assertEqual(web.calls, [])
        self.assertEqual(limiter.calls, 0)
        self.assertEqual(query_service.story_calls, [("E99", None)])

    async def test_freeform_ask_still_fuses_local_archive_and_tavily(self) -> None:
        candidate = _entry(7, "英伟达盘后波动", "本地存档：英伟达盘后财报指引引发波动。")
        query_service = FakeQueryService(candidates=[candidate])
        llm = FakeLLM(
            QaAnswerResult(
                answer_zh="英伟达股价波动主要来自财报指引与宏观利率预期。[#7] 盘后报道也提到订单变化。[W1]",
                citations=[
                    QaCitation(
                        intel_id=7,
                        title_zh="英伟达盘后波动",
                        published_at_uk="2026-12-06 12:00 GMT",
                        url="https://news.example.com/local/7",
                    )
                ],
            )
        )
        web = FakeWebSearch()

        answer, used_llm = await answer_question(
            llm_client=llm,
            query_service=query_service,
            rate_limiter=FakeRateLimiter(),
            question="今天英伟达股价为什么波动",
            web_search=web,
        )

        self.assertTrue(used_llm)
        self.assertEqual(query_service.story_calls, [])
        self.assertEqual(query_service.ask_queries, ["今天英伟达股价为什么波动"])
        self.assertEqual(len(web.calls), 1)
        self.assertEqual(web.calls[0]["query"], "今天英伟达股价为什么波动")
        self.assertIn("↳ <code>#7</code>", answer)
        self.assertIn("🌐 <code>[W1]</code>", answer)
        self.assertIn("Tavily 联网", answer)

    async def test_story_llm_failure_degrades_to_linked_and_web_snippets(self) -> None:
        query_service = FakeQueryService(stories={"E2": _e2_story()})
        llm = FakeLLM(error=TransientLLMError("upstream down"))
        web = FakeWebSearch()

        answer, used_llm = await answer_question(
            llm_client=llm,
            query_service=query_service,
            rate_limiter=FakeRateLimiter(),
            question="E2 为什么欧盟反对？",
            web_search=web,
        )

        self.assertFalse(used_llm)
        self.assertIn("保护模式", answer)
        self.assertIn("欧盟关税细节", answer)
        self.assertIn("🌐 <code>[W1]</code>", answer)
        self.assertIn("Tavily 联网", answer)


class StoryQueryServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_story_lookup_attaches_first_six_linked_entries(self) -> None:
        class FakeStoryRepo:
            def __init__(self) -> None:
                self.calls: list[tuple[str, str | None]] = []

            async def get_story_by_code(
                self, story_code: str, *, uk_date: str | None = None
            ) -> dict[str, Any] | None:
                self.calls.append((story_code, uk_date))
                return {"story_code": "E2", "entry_ids": list(range(1, 9))}

        class FakeIntelRepo:
            def __init__(self) -> None:
                self.requested: list[int] = []

            async def get_entries_with_raw(self, intel_ids: list[int]) -> list[dict[str, Any]]:
                self.requested = list(intel_ids)
                return [_entry(intel_id, f"条目 {intel_id}", "正文") for intel_id in intel_ids]

        story_repo = FakeStoryRepo()
        intel_repo = FakeIntelRepo()
        service = QueryService(
            intel_repo=intel_repo,  # type: ignore[arg-type]
            entity_repo=None,  # type: ignore[arg-type]
            digest_repo=None,  # type: ignore[arg-type]
            story_repo=story_repo,
        )

        story = await service.get_story_for_deep_ask("e2", uk_date="2026-12-06")

        self.assertIsNotNone(story)
        assert story is not None
        self.assertEqual(story_repo.calls, [("e2", "2026-12-06")])
        self.assertEqual(intel_repo.requested, [1, 2, 3, 4, 5, 6])
        self.assertEqual(len(story["linked_entries"]), 6)

    async def test_story_lookup_without_repo_returns_none(self) -> None:
        service = QueryService(
            intel_repo=None,  # type: ignore[arg-type]
            entity_repo=None,  # type: ignore[arg-type]
            digest_repo=None,  # type: ignore[arg-type]
        )
        self.assertIsNone(await service.get_story_for_deep_ask("E1"))


if __name__ == "__main__":
    unittest.main()
