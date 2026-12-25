"""Offline v0.3.1 tests for evening photo curation, budget and multimodal LLM wiring."""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from PIL import Image

from src.pipeline.html_options import HtmlOptions
from src.common.schemas import EveningSelectionPlan, EveningStoryDossier, EveningStoryPlanItem
from src.config import EnvSettings
from src.engine.rate_limiter import RateLimiter
from src.pipeline.digest_synthesizer import run_daily_digest
from src.pipeline.html_renderer import render_evening_html
from src.pipeline.llm_client import LLMClient, SchemaValidationError, UpstreamThrottleError
from src.pipeline.photo_curator import (
    PhotoCurationDecision,
    _article_urls,
    curate_evening_photos,
    enforce_photo_budget,
    sanitize_photo_caption,
    select_photo_target_codes,
)
from src.pipeline.photo_fetcher import PhotoCandidate
from tests.test_l4_digests_v2 import (
    NOW_MS, FakeArchive, FakeDigestRepo, FakeIntelRepo, FakeStoryRepo, ScriptedLLM,
    _by_topic_four, _fake_enrichment,
)


def _jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (800, 450), color="blue").save(buffer, format="JPEG")
    return buffer.getvalue()


def _candidate(url: str = "https://example.com/a.jpg") -> PhotoCandidate:
    return PhotoCandidate(image_url=url, article_url="https://example.com/a", credit="BBC",
                          source_caption="Reuters photo", raw_bytes=_jpeg(),
                          width=800, height=450, thumb_b64="AAAA")


def _stories() -> list[dict[str, Any]]:
    return [
        {"story_code": "E1", "topic": "headlines", "entry_ids": [1]},
        {"story_code": "E2", "topic": "politics", "entry_ids": [2]},
        {"story_code": "E3", "topic": "finance", "entry_ids": [3]},
        {"story_code": "E4", "topic": "tech_ai", "entry_ids": [4]},
        {"story_code": "E5", "topic": "finance", "entry_ids": [5]},
        {"story_code": "E6", "topic": "headlines", "entry_ids": [6]},
        {"story_code": "E7", "topic": "politics", "entry_ids": [7]},
    ]


def _entries() -> dict[int, dict[str, Any]]:
    scores = {1: 5, 2: 6, 3: 7, 4: 8, 5: 9, 6: 10, 7: 1}
    return {i: {"id": i, "importance_score": s, "url": f"https://example.com/{i}",
                "source_name": "BBC"} for i, s in scores.items()}


class TargetSelectionTests(unittest.TestCase):
    def test_four_topic_leads_then_top_scores(self) -> None:
        codes = select_photo_target_codes(_stories(), _entries(), max_photos=6)
        self.assertEqual(codes, ["E1", "E2", "E3", "E4", "E6", "E5"])
        self.assertEqual(select_photo_target_codes(_stories(), _entries(), max_photos=0), [])


class CaptionTests(unittest.TestCase):
    def test_sanitizes_urls_script_newlines_and_prefix(self) -> None:
        text = sanitize_photo_caption(
            "央行\n<script>alert(1)</script> https://evil.example/x 维持利率",
            is_file_photo=True, headline="英国央行")
        self.assertNotIn("<", text)
        self.assertNotIn("http", text)
        self.assertNotIn("\n", text)
        self.assertTrue(text.startswith("资料图："))
        self.assertLessEqual(len(text), 48)
        self.assertLessEqual(len(sanitize_photo_caption("字" * 90, is_file_photo=False, headline="x")), 48)

    def test_empty_falls_back_to_headline(self) -> None:
        text = sanitize_photo_caption("   ", is_file_photo=True, headline="英国央行维持利率不变")
        self.assertEqual(text, "资料图：英国央行维持利率不变相关报道配图")


class _FakeLLM:
    def __init__(self, decision: Any = None, *, exc: Exception | None = None, delay: float = 0.0) -> None:
        self.decision, self.exc, self.delay = decision, exc, delay
        self.calls: list[dict[str, Any]] = []

    async def complete_json_multimodal(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.decision


async def _fake_fetch(*_args: Any, **_kwargs: Any) -> list[PhotoCandidate]:
    return [_candidate()]


class CurateTests(unittest.IsolatedAsyncioTestCase):
    def _kwargs(self, llm: _FakeLLM, client: httpx.AsyncClient, **extra: Any) -> dict[str, Any]:
        return dict(
            llm_client=llm, stories=_stories()[:1], entries_by_id=_entries(),
            enriched_by_code={"E1": {"facts_web": [{"title": "fact", "url": "https://facts.example/1"}]}},
            target_date="2026-12-08", max_photos=6, http_client=client, **extra)

    async def test_rejects_all_when_choice_none(self) -> None:
        async with httpx.AsyncClient() as client:
            with patch("src.pipeline.photo_curator.fetch_story_photo_candidates", new=_fake_fetch):
                llm = _FakeLLM(PhotoCurationDecision(choice=None))
                photos = await curate_evening_photos(**self._kwargs(llm, client))
        self.assertEqual(photos, {})
        self.assertEqual(llm.calls[0]["stage"], "photo_curate")

    async def test_accepts_choice_and_prefixes_file_photo_caption(self) -> None:
        async with httpx.AsyncClient() as client:
            with patch("src.pipeline.photo_curator.fetch_story_photo_candidates", new=_fake_fetch):
                llm = _FakeLLM(PhotoCurationDecision(choice=1, caption_zh="央行维持利率", is_file_photo=True))
                photos = await curate_evening_photos(**self._kwargs(llm, client))
        self.assertIn("E1", photos)
        self.assertTrue(photos["E1"]["caption"].startswith("资料图："))
        self.assertTrue(photos["E1"]["data_uri"].startswith("data:image/webp;base64,"))

    async def test_llm_error_never_raises(self) -> None:
        async with httpx.AsyncClient() as client:
            with patch("src.pipeline.photo_curator.fetch_story_photo_candidates", new=_fake_fetch):
                with self.assertLogs("src.pipeline.photo_curator", level="WARNING"):
                    photos = await curate_evening_photos(
                        **self._kwargs(_FakeLLM(exc=RuntimeError("HTTP 400")), client))
        self.assertEqual(photos, {})

    async def test_hard_timeout_logs_and_returns_partial(self) -> None:
        async with httpx.AsyncClient() as client:
            with patch("src.pipeline.photo_curator.fetch_story_photo_candidates", new=_fake_fetch):
                with self.assertLogs("src.pipeline.photo_curator", level="WARNING") as logs:
                    photos = await curate_evening_photos(
                        **self._kwargs(_FakeLLM(PhotoCurationDecision(choice=1), delay=0.2), client, timeout_sec=0.05))
        self.assertEqual(photos, {})
        self.assertTrue(any("timed out" in line for line in logs.output))


class BudgetTests(unittest.TestCase):
    def _selected(self, count: int) -> list[tuple[str, PhotoCandidate, PhotoCurationDecision, str]]:
        cand = _candidate()
        return [(f"E{i + 1}", cand, PhotoCurationDecision(choice=1), f"图注{i}") for i in range(count)]

    def test_downgrades_quality_then_keeps_all_that_fit(self) -> None:
        qualities: list[int] = []

        def fake_encode(_raw: bytes, *, quality: int = 64, **_kw: Any):
            qualities.append(quality)
            size = 250_000 if quality == 64 else 180_000
            return "data:image/webp;base64," + "A" * size, size, 960, 540

        with patch("src.pipeline.photo_curator.crop_and_encode_webp", new=fake_encode):
            photos = enforce_photo_budget(self._selected(2))
        self.assertEqual(len(photos), 2)
        self.assertEqual(qualities, [64, 64, 54, 54])

    def test_drops_lowest_priority_tail_when_still_over(self) -> None:
        def fake_encode(_raw: bytes, *, quality: int = 64, **_kw: Any):
            return "data:image/webp;base64," + "A" * 300_000, 300_000, 960, 540

        with patch("src.pipeline.photo_curator.crop_and_encode_webp", new=fake_encode):
            photos = enforce_photo_budget(self._selected(2))
        self.assertEqual(list(photos), ["E1"])


class _UsageRepo:
    def __init__(self) -> None:
        self.usage_logs: list[dict[str, Any]] = []

    async def log_llm_usage(self, **kwargs: Any) -> None:
        self.usage_logs.append(kwargs)

    async def get_usage_since(self, since_ms: int) -> dict[str, int]:
        _ = since_ms
        return {"requests": 0, "total_tokens": 0}


class _StubLimiter:
    def __init__(self) -> None:
        self.cooldowns: list[float] = []

    async def acquire(self, stage: str, est_tokens: int = 1500) -> str:
        return f"lease-{stage}-{est_tokens}"

    async def release(self, lease_id: str, *, actual_tokens: int | None = None) -> None:
        return None

    def set_cooldown(self, seconds: float) -> None:
        self.cooldowns.append(seconds)

    def cooldown_remaining_sec(self) -> float:
        return 0.0


def _settings(**overrides: Any) -> EnvSettings:
    base = {
        "_env_file": None, "LLM_API_KEY": "sk-test-valid-key-1234567890",
        "LLM_BASE_URL": "https://llm.example.com/v1",
        "LLM_MODEL": "test-model", "LLM_SYNTHESIS_MODEL": "test-vision-model",
        "TELEGRAM_BOT_TOKEN": "123456:ABCDEF_valid_bot_token", "TELEGRAM_CHAT_ID": 123456789,
        "INTEL_INGEST_TOKEN": "i" * 36, "INTEL_READ_TOKEN": "r" * 36,
    }
    base.update(overrides)
    return EnvSettings(**base)


class MultimodalClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_routes_to_synthesis_model_and_strips_response_format_once(self) -> None:
        payloads: list[dict[str, Any]] = []
        answer = json.dumps({"choice": 1, "focal_x": 0.4, "focal_y": 0.3,
                             "caption_zh": "图注", "is_file_photo": True})

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            payloads.append(body)
            if "response_format" in body:
                return httpx.Response(400, json={"error": {"message": "response_format unsupported with image_url"}})
            return httpx.Response(200, json={
                "choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "output_tokens": 5}})

        client = LLMClient(_settings(), _StubLimiter(), _UsageRepo(),
                                transport=httpx.MockTransport(handler))
        try:
            content = [{"type": "text", "text": "pick"},
                       {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}]
            result = await client.complete_json_multimodal(
                stage="photo_curate", system_prompt="sys", user_content=content,
                schema_cls=PhotoCurationDecision, max_tokens=512)
        finally:
            await client.close()
        self.assertEqual(result.choice, 1)
        self.assertEqual(payloads[0]["model"], "test-vision-model")
        self.assertIn("response_format", payloads[0])
        self.assertNotIn("response_format", payloads[1])
        self.assertEqual(payloads[1]["messages"][1]["content"], content)

    async def test_photo_curate_400_does_not_trigger_global_cooldown(self) -> None:
        limiter = _StubLimiter()
        client = LLMClient(
            _settings(), limiter, _UsageRepo(),
            transport=httpx.MockTransport(lambda _req: httpx.Response(400, json={"error": {"message": "image_url rejected"}})),
        )
        try:
            with self.assertRaises(UpstreamThrottleError):
                await client.complete_json_multimodal(
                    stage="photo_curate", system_prompt="sys",
                    user_content=[{"type": "text", "text": "pick"}],
                    schema_cls=PhotoCurationDecision, max_tokens=256,
                )
        finally:
            await client.close()
        self.assertEqual(limiter.cooldowns, [])

    async def test_multimodal_extracts_embedded_json_and_raises_schema_error_on_garbage(self) -> None:
        responses = iter([
            'Here is my pick: {"choice": 1, "focal_x": 0.5, "focal_y": 0.4, "caption_zh": "图注", "is_file_photo": true} thanks.',
            "not json at all",
        ])

        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "choices": [{"message": {"content": next(responses)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "output_tokens": 5}})

        client = LLMClient(_settings(), _StubLimiter(), _UsageRepo(), transport=httpx.MockTransport(handler))
        try:
            parsed = await client.complete_json_multimodal(
                stage="photo_curate", system_prompt="sys",
                user_content=[{"type": "text", "text": "pick"}],
                schema_cls=PhotoCurationDecision, max_tokens=256,
            )
            self.assertEqual(parsed.choice, 1)
            with self.assertRaises(SchemaValidationError):
                await client.complete_json_multimodal(
                    stage="photo_curate", system_prompt="sys",
                    user_content=[{"type": "text", "text": "pick"}],
                    schema_cls=PhotoCurationDecision, max_tokens=256,
                )
        finally:
            await client.close()

    def test_article_urls_passes_empty_labels_for_clean_publisher_credits(self) -> None:
        urls = _article_urls(
            {"entry_ids": [1]},
            {1: {"id": 1, "source_id": "rss_bbc_world", "url": "https://www.bbc.co.uk/news/1"}},
            {"facts_web": [{"title": "Very Long English Headline", "url": "https://www.aljazeera.com/news/2"}]},
        )
        self.assertEqual(urls, [("", "https://www.bbc.co.uk/news/1"), ("", "https://www.aljazeera.com/news/2")])

    async def test_real_rate_limiter_accepts_photo_curate_stage(self) -> None:
        repo = _UsageRepo()
        limiter = RateLimiter(repo)
        answer = json.dumps({"choice": 1, "focal_x": 0.5, "focal_y": 0.4, "caption_zh": "图注", "is_file_photo": True})
        transport = httpx.MockTransport(
            lambda _req: httpx.Response(200, json={
                "choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "output_tokens": 5},
            })
        )
        client = LLMClient(_settings(), limiter, repo, transport=transport)
        try:
            result = await client.complete_json_multimodal(
                stage="photo_curate", system_prompt="sys",
                user_content=[{"type": "text", "text": "pick"}],
                schema_cls=PhotoCurationDecision, max_tokens=256,
            )
        finally:
            await client.close()
        self.assertEqual(result.choice, 1)

    async def test_photo_curate_uses_low_reasoning_effort_even_when_synthesis_is_high(self) -> None:
        captured: list[dict[str, Any]] = []
        answer = json.dumps({"choice": 1, "focal_x": 0.5, "focal_y": 0.4, "caption_zh": "图注", "is_file_photo": True})

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={
                "choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "output_tokens": 5},
            })

        client = LLMClient(
            _settings(), _StubLimiter(), _UsageRepo(), transport=httpx.MockTransport(handler),
            worker_reasoning_effort="low", synthesis_reasoning_effort="high",
        )
        try:
            result = await client.complete_json_multimodal(
                stage="photo_curate", system_prompt="sys",
                user_content=[{"type": "text", "text": "pick"}],
                schema_cls=PhotoCurationDecision, max_tokens=4096,
            )
        finally:
            await client.close()
        self.assertEqual(result.choice, 1)
        self.assertEqual(captured[0].get("reasoning_effort"), "low")


class RenderPhotoTests(unittest.TestCase):
    _PHOTO = {"data_uri": "data:image/webp;base64,AAAA", "width": 960, "height": 540,
              "caption": "<script>图注</script>", "credit": "Reuters <b>", "alt": "alt <x>"}
    _STORY = {"story_code": "E1", "topic": "finance", "headline": "央行", "facts_text": "事实。",
              "visual_blocks": {"deck": "导语。", "key_figures": [
                  {"num": "4.5", "label": "利率"}, {"num": "7", "label": "票"}]}}

    def _render(self, photo: Any) -> str:
        return render_evening_html(
            run_key="2026-12-08-pm", target_date="2026-12-08", stories=[self._STORY],
            entries_by_id={}, funnel_stats=None, font_css="", photos_by_code={"E1": photo})

    def test_photo_opens_the_full_text_and_is_escaped(self) -> None:
        html = self._render(self._PHOTO)
        self.assertLess(html.index('<p class="deck">'), html.index('<figure class="story-photo">'))
        self.assertLess(html.index('class="figs-wrap"'), html.index('<details class="more">'))
        self.assertLess(html.index('<details class="more">'), html.index('<figure class="story-photo">'))
        self.assertIn("&lt;script&gt;图注&lt;/script&gt;", html)
        self.assertNotIn("<script>图注", html)
        self.assertIn("图：Reuters &lt;b&gt;", html)

    def test_photo_after_h3_without_deck(self) -> None:
        story = dict(self._STORY, visual_blocks={})
        html = render_evening_html(
            run_key="2026-12-08-pm", target_date="2026-12-08", stories=[story], entries_by_id={},
            funnel_stats=None, font_css="", photos_by_code={"E1": self._PHOTO})
        self.assertLess(html.index("<h3>"), html.index('<figure class="story-photo">'))

    def test_rejects_external_and_svg_uris(self) -> None:
        for bad in ("http://evil.example/x.jpg", "data:image/svg+xml;base64,AAAA", "data:image/webp;base64,!!"):
            self.assertNotIn('<figure class="story-photo">', self._render({**self._PHOTO, "data_uri": bad}))
        self.assertNotIn('<figure class="story-photo">', self._render({**self._PHOTO, "width": 0}))


class _HtmlArchive(FakeArchive):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.html: dict[str, str] = {}

    def write_html(self, run_key: str, content: str) -> Path:
        target = self.root / f"{run_key}.html"
        target.write_text(content, encoding="utf-8")
        self.html[run_key] = content
        return target


class EndToEndPhotoTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_daily_digest_embeds_photo_only_in_html(self) -> None:
        plan = EveningSelectionPlan(stories=[
            EveningStoryPlanItem(topic="headlines", headline_hint="Fed", entry_ids=[1]),
            EveningStoryPlanItem(topic="politics", headline_hint="EU", entry_ids=[3]),
            EveningStoryPlanItem(topic="finance", headline_hint="NVDA", entry_ids=[5]),
            EveningStoryPlanItem(topic="tech_ai", headline_hint="AI", entry_ids=[7]),
        ])

        def dossier(_sys: str, _usr: str) -> EveningStoryDossier:
            return EveningStoryDossier(headline="深度故事", verified_facts="事实层。",
                                       perspectives="立场层。", community_and_experts="社区观点。")

        photo = {"data_uri": "data:image/webp;base64,AAAA", "width": 960, "height": 540,
                 "caption": "资料图：测试", "credit": "BBC", "alt": "资料图：测试"}
        story_repo = FakeStoryRepo()
        llm = ScriptedLLM({"digest_select": plan, "digest_dossier": dossier})

        async def fake_curate(**_kwargs: Any) -> dict[str, dict[str, Any]]:
            return {"E1": photo}

        with tempfile.TemporaryDirectory() as tmp, patch(
                "src.pipeline.digest_synthesizer.enrich_evening_stories", new=_fake_enrichment), patch(
                "src.pipeline.digest_synthesizer.curate_evening_photos", new=fake_curate):
            archive = _HtmlArchive(Path(tmp))
            await run_daily_digest(
                llm_client=llm, intel_repo=FakeIntelRepo(_by_topic_four()), digest_repo=FakeDigestRepo(),
                markdown_archive=archive, story_repo=story_repo, web_search=object(),
                uk_date="2026-12-07", now_ms=NOW_MS, options=HtmlOptions(embed_fonts=False, images=True, max_photos=6))

        html = archive.html["2026-12-07-pm"]
        self.assertIn(photo["data_uri"], html)
        self.assertEqual(html.count('<figure class="story-photo">'), 1)
        for call in story_repo.replace_calls:
            for story in call["stories"]:
                self.assertNotIn("data:image", json.dumps(story, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
