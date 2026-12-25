"""Offline tests for v0.2.0 Tavily least-used rotation and synthesis-model LLM client (L4)."""

from __future__ import annotations

import json
import unittest
from typing import Any

import httpx

from src.common.schemas import TriageResult
from src.config import EnvSettings
from src.pipeline.llm_client import LLMClient, TransientLLMError
from src.pipeline.web_search import TavilySearchClient

_FIXED_MS = 1_796_567_520_000  # 2026-12-06 14:32 UTC/GMT
_UK_DATE = "2026-12-06"

_TRIAGE_JSON = json.dumps(
    {"keep": True, "importance_score": 8, "topic": "tech_ai", "reason": "high signal"}
)
_TAVILY_OK = {"results": [{"title": "Latest", "url": "https://example.com/latest", "content": "ok"}]}


def _make_settings(**overrides: Any) -> EnvSettings:
    base: dict[str, Any] = {
        "_env_file": None,
        "LLM_API_KEY": "sk-test-valid-key-1234567890",
        "LLM_BASE_URL": "https://llm.example.com/v1",
        "LLM_MODEL": "test-model",
        "TELEGRAM_BOT_TOKEN": "123456:ABCDEF_valid_bot_token",
        "TELEGRAM_CHAT_ID": 123456789,
        "INTEL_INGEST_TOKEN": "i" * 36,
        "INTEL_READ_TOKEN": "r" * 36,
    }
    base.update(overrides)
    return EnvSettings(**base)


async def _noop_sleep(_: float) -> None:
    return None


def _chat_resp(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "output_tokens": 50},
        },
    )


class _UsageRepo:
    def __init__(self) -> None:
        self.usage_logs: list[dict[str, Any]] = []

    async def log_llm_usage(self, **kwargs: Any) -> None:
        self.usage_logs.append(kwargs)


class _StubLimiter:
    """Minimal rate-limiter stand-in recording cooldowns and lease counts."""

    def __init__(self) -> None:
        self.cooldowns: list[float] = []
        self.acquires = 0
        self.releases = 0

    async def acquire(self, stage: str, est_tokens: int = 1500) -> str:
        _ = est_tokens
        self.acquires += 1
        return f"lease-{stage}-{self.acquires}"

    async def release(self, lease_id: str, *, actual_tokens: int | None = None) -> None:
        _ = (lease_id, actual_tokens)
        self.releases += 1

    def set_cooldown(self, seconds: float) -> None:
        self.cooldowns.append(seconds)

    def cooldown_remaining_sec(self) -> float:
        return 0.0


def _tavily_payloads(handler_calls: list[str], *, fail_key: str | None = None, code: int = 429):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        handler_calls.append(body["api_key"])
        if fail_key is not None and body["api_key"] == fail_key:
            return httpx.Response(code, json={"error": "quota"})
        return httpx.Response(200, json=_TAVILY_OK)
    return handler


class TavilyLeastUsedRoundRobinTests(unittest.IsolatedAsyncioTestCase):
    async def test_four_searches_alternate_keys_balanced(self) -> None:
        seen: list[str] = []
        client = TavilySearchClient(
            ["tvly-key-one", "tvly-key-two"],
            transport=httpx.MockTransport(_tavily_payloads(seen)),
            now_ms_fn=lambda: _FIXED_MS,
        )
        try:
            metas = []
            for query in ("news one", "news two", "news three", "news four"):
                results, meta = await client.search(query)
                self.assertEqual(len(results), 1)
                metas.append(meta)

            self.assertEqual(seen, ["tvly-key-one", "tvly-key-two", "tvly-key-one", "tvly-key-two"])
            self.assertEqual(
                [m["used_label"] for m in metas], ["Key#1", "Key#2", "Key#1", "Key#2"]
            )
            self.assertEqual(
                [m["used_slot"] for m in metas],
                ["tavily-key-1", "tavily-key-2", "tavily-key-1", "tavily-key-2"],
            )

            snapshot = await client.get_usage_snapshot()
            used = {item["slot"]: item["used"] for item in snapshot["keys"]}
            self.assertEqual(used, {"tavily-key-1": 2, "tavily-key-2": 2})
            self.assertEqual(await client.get_daily_used_count(_UK_DATE), 4)
            self.assertEqual(await client.get_daily_used_count("2026-12-07"), 0)
        finally:
            await client.close()

    async def test_failover_on_429_and_432(self) -> None:
        for code in (429, 432):
            with self.subTest(code=code):
                seen: list[str] = []
                client = TavilySearchClient(
                    ["tvly-key-one", "tvly-key-two"],
                    transport=httpx.MockTransport(
                        _tavily_payloads(seen, fail_key="tvly-key-one", code=code)
                    ),
                    now_ms_fn=lambda: _FIXED_MS,
                )
                try:
                    results, meta = await client.search("failover query")
                    self.assertEqual(len(results), 1)
                    self.assertEqual(meta["status"], "ok")
                    self.assertEqual(meta["used_slot"], "tavily-key-2")
                    self.assertEqual(seen, ["tvly-key-one", "tvly-key-two"])

                    if code == 432:
                        seen.clear()
                        await client.search("after quota exhaustion")
                        self.assertEqual(seen, ["tvly-key-two"])
                        self.assertEqual(await client.get_daily_used_count(_UK_DATE), 2)
                    else:
                        self.assertEqual(await client.get_daily_used_count(_UK_DATE), 1)
                finally:
                    await client.close()

    async def test_payload_filters_and_basic_depth(self) -> None:
        payloads: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json=_TAVILY_OK)

        client = TavilySearchClient(
            ["tvly-key-one", "tvly-key-two"], transport=httpx.MockTransport(handler)
        )
        try:
            await client.search(
                "EU policy",
                max_results=4,
                topic="news",
                days=3,
                include_domains=["reuters.com"],
                exclude_domains=["example.org"],
            )
            body = payloads[0]
            self.assertEqual(body["search_depth"], "basic")
            self.assertEqual(body["topic"], "news")
            self.assertEqual(body["days"], 3)
            self.assertEqual(body["max_results"], 4)
            self.assertEqual(body["include_domains"], ["reuters.com"])
            self.assertEqual(body["exclude_domains"], ["example.org"])

            await client.search("plain query")
            plain = payloads[1]
            self.assertEqual(plain["search_depth"], "basic")
            self.assertEqual(plain["topic"], "general")
            self.assertNotIn("days", plain)
            self.assertNotIn("time_range", plain)
            self.assertNotIn("include_domains", plain)
            self.assertNotIn("exclude_domains", plain)

            await client.search("empty filters", include_domains=[], exclude_domains=[])
            empty = payloads[2]
            self.assertNotIn("include_domains", empty)
            self.assertNotIn("exclude_domains", empty)
        finally:
            await client.close()

    async def test_time_range_payload_and_days_omission(self) -> None:
        payloads: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json=_TAVILY_OK)

        client = TavilySearchClient(["tvly-key-one"], transport=httpx.MockTransport(handler))
        try:
            await client.search(
                "weekly community debate", max_results=4, topic="general", time_range="week"
            )
            weekly = payloads[0]
            self.assertEqual(weekly["time_range"], "week")
            self.assertNotIn("days", weekly)

            await client.search("breaking news", topic="news", days=3, time_range="day")
            daily = payloads[1]
            self.assertEqual(daily["days"], 3)
            self.assertEqual(daily["time_range"], "day")

            await client.search("default window")
            self.assertNotIn("time_range", payloads[2])
            self.assertNotIn("days", payloads[2])
        finally:
            await client.close()


class SynthesisModelAndReasoningTests(unittest.IsolatedAsyncioTestCase):
    async def test_stage_aware_timeouts(self) -> None:
        client = LLMClient(
            _make_settings(), _StubLimiter(), _UsageRepo(),
            transport=httpx.MockTransport(lambda _request: _chat_resp(_TRIAGE_JSON)),
            sleep_fn=_noop_sleep,
        )
        try:
            self.assertEqual(client._timeout_for("morning_brief").read, 240.0)
            self.assertEqual(client._timeout_for("digest_dossier").read, 240.0)
            self.assertEqual(client._timeout_for("triage").read, 120.0)
            self.assertEqual(client._timeout_for("extract").read, 120.0)
        finally:
            await client.close()

    async def test_empty_read_timeout_reports_class_name(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("", request=request)

        client = LLMClient(
            _make_settings(), _StubLimiter(), _UsageRepo(),
            transport=httpx.MockTransport(handler), sleep_fn=_noop_sleep,
        )
        try:
            with self.assertRaises(TransientLLMError) as caught:
                await client.complete_json(
                    stage="triage", system_prompt="sys", user_prompt="usr",
                    schema_cls=TriageResult, max_tokens=256,
                )
            message = str(caught.exception)
            self.assertIn("ReadTimeout", message)
            self.assertNotEqual(message.strip(), "LLM transport error:")
        finally:
            await client.close()

    async def test_synthesis_model_overrides_dossier_only(self) -> None:
        payloads: list[dict[str, Any]] = []
        repo = _UsageRepo()
        limiter = _StubLimiter()
        settings = _make_settings(LLM_SYNTHESIS_MODEL="test-vision-model")

        def handler(request: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(request.content.decode("utf-8")))
            return _chat_resp(_TRIAGE_JSON)

        client = LLMClient(
            settings, limiter, repo, transport=httpx.MockTransport(handler), sleep_fn=_noop_sleep
        )
        try:
            await client.complete_json(
                stage="triage", system_prompt="sys", user_prompt="usr",
                schema_cls=TriageResult, max_tokens=256,
            )
            await client.complete_json(
                stage="digest_dossier", system_prompt="sys", user_prompt="usr",
                schema_cls=TriageResult, max_tokens=2048,
            )

            self.assertEqual(payloads[0]["model"], "test-model")
            self.assertEqual(payloads[1]["model"], "test-vision-model")

            by_stage = {log["stage"]: log["model_name"] for log in repo.usage_logs}
            self.assertEqual(by_stage["triage"], "test-model")
            self.assertEqual(by_stage["digest_dossier"], "test-vision-model")
        finally:
            await client.close()

    async def test_400_max_tokens_too_large_retries_smaller_without_cooldown(self) -> None:
        payloads: list[dict[str, Any]] = []
        limiter = _StubLimiter()

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            payloads.append(body)
            if int(body["max_tokens"]) > 8192:
                return httpx.Response(400, json={"error": {"message": "max_tokens too large"}})
            return _chat_resp(_TRIAGE_JSON)

        client = LLMClient(
            _make_settings(), limiter, _UsageRepo(), transport=httpx.MockTransport(handler), sleep_fn=_noop_sleep
        )
        try:
            result = await client.complete_json(
                stage="triage",
                system_prompt="sys",
                user_prompt="usr",
                schema_cls=TriageResult,
                max_tokens=30720,
            )
            self.assertEqual(result.importance_score, 8)
            self.assertEqual([p["max_tokens"] for p in payloads], [30720, 16384, 8192])
            self.assertEqual(limiter.acquires, 1)
            self.assertEqual(limiter.cooldowns, [])
        finally:
            await client.close()

    async def test_400_unsupported_reasoning_effort_retries_without_cooldown(self) -> None:
        payloads: list[dict[str, Any]] = []
        repo = _UsageRepo()
        limiter = _StubLimiter()
        settings = _make_settings()

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            payloads.append(body)
            if "reasoning_effort" in body:
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "message": "Unsupported parameter: reasoning_effort",
                            "type": "invalid_request_error",
                        }
                    },
                )
            return _chat_resp(_TRIAGE_JSON)

        client = LLMClient(
            settings,
            limiter,
            repo,
            transport=httpx.MockTransport(handler),
            sleep_fn=_noop_sleep,
            synthesis_reasoning_effort="high",
        )
        try:
            result = await client.complete_json(
                stage="digest", system_prompt="sys", user_prompt="usr",
                schema_cls=TriageResult, max_tokens=2048,
            )
            self.assertEqual(result.importance_score, 8)
            self.assertEqual(len(payloads), 2)
            self.assertEqual(payloads[0]["reasoning_effort"], "high")
            self.assertNotIn("reasoning_effort", payloads[1])
            self.assertEqual(limiter.cooldowns, [])
            self.assertEqual(limiter.acquires, 1)
            self.assertIn("reasoning_effort", client._router.current().compat._dropped[settings.LLM_MODEL])
            self.assertEqual([row["error_code"] for row in repo.usage_logs], ["PARAM_REJECTED", None])
            self.assertTrue(repo.usage_logs[1]["success"])

            await client.complete_json(
                stage="digest", system_prompt="sys", user_prompt="usr",
                schema_cls=TriageResult, max_tokens=2048,
            )
            self.assertEqual(len(payloads), 3)
            self.assertNotIn("reasoning_effort", payloads[2])
            self.assertEqual(limiter.cooldowns, [])
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
