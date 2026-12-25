"""0.9.0: a backup model endpoint, local models, dry runs and the doctor command."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import BaseModel, ValidationError

from src import doctor
from src.briefing_service import BriefingService
from src.collectors.http_safe import FetchError
from src.common.schemas import EveningSelectionPlan, EveningStoryDossier, EveningStoryPlanItem
from src.common.time_utils import now_utc_ms
from src.config import AppConfig, EnvSettings, PipelineConfig, SourceConfig
from src.dry_run import dry_run
from src.engine.rate_limiter import RateLimiter
from src.pipeline.llm_client import LLMClient, TransientLLMError
from src.storage.db.core import IntelDatabase
from src.storage.db.digest_repo import DigestRepo
from src.storage.db.intel_repo import IntelRepo
from src.storage.db.story_repo import StoryRepo
from src.storage.markdown_archive import MarkdownArchive
from tests.test_l4_digests_v2 import FakeIntelRepo, ScriptedLLM, _entry


def _settings(**extra: Any) -> EnvSettings:
    values: dict[str, Any] = {
        "LLM_API_KEY": "sk-main-key-123456", "LLM_BASE_URL": "https://main.example.com/v1", "LLM_MODEL": "main-model",
        "TELEGRAM_BOT_TOKEN": "123456:ABCDEF_valid_bot_token", "TELEGRAM_CHAT_ID": 42,
        "INTEL_INGEST_TOKEN": "i" * 36, "INTEL_READ_TOKEN": "r" * 36, **extra}
    return EnvSettings(_env_file=None, **values)  # type: ignore[call-arg]


BACKUP = {
    "LLM_FALLBACK_BASE_URL": "https://backup.example.com/v1", "LLM_FALLBACK_API_KEY": "sk-backup-key-123",
    "LLM_FALLBACK_MODEL": "backup-model"}


class Answer(BaseModel):
    ok: bool


class FallbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.db = IntelDatabase(":memory:")
        await self.db.init()
        self.addAsyncCleanup(self.db.close)
        self.down: set[str] = {"main.example.com"}
        self.status = 503
        self.seen: list[tuple[str, str, str]] = []
        self.clock = 0.0
        self.notices: list[str] = []

    def client(self, **settings: Any) -> LLMClient:
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.seen.append((request.url.host, body["model"], request.headers["Authorization"]))
            if request.url.host in self.down:
                return httpx.Response(self.status, text="down")
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}}]})

        async def on_switch(notice: str) -> None:
            self.notices.append(notice)

        repo = DigestRepo(self.db)
        self.limiter = RateLimiter(repo, sleep_fn=AsyncMock(), max_rpm=600)
        client = LLMClient(
            _settings(**settings), self.limiter, repo, transport=httpx.MockTransport(handler), sleep_fn=AsyncMock(),
            mono_fn=lambda: self.clock, on_switch=on_switch)
        self.addAsyncCleanup(client.close)
        return client

    async def ask(self, client: LLMClient, stage: str = "digest_dossier") -> list[str]:
        self.seen.clear()
        await client.complete_json(stage=stage, system_prompt="s", user_prompt="u", schema_cls=Answer)
        return [host.split(".")[0] for host, _, _ in self.seen]

    async def test_the_same_call_moves_to_the_backup(self) -> None:
        client = self.client(**BACKUP)
        self.assertEqual(await self.ask(client), ["main", "main", "main", "backup"])
        self.assertEqual(self.seen[-1][1:], ("backup-model", "Bearer sk-backup-key-123"))
        self.assertEqual(await self.ask(client), ["backup"])
        self.assertEqual(self.limiter.cooldown_remaining_sec(), 0)

    async def test_entries_can_name_the_model_that_wrote_them(self) -> None:
        client = self.client(**BACKUP)
        await self.ask(client, "extract")
        self.assertEqual(client.last_extraction_model, "backup-model")
        await self.ask(client, "digest_brief")
        self.down.clear()
        self.clock = 301.0
        await self.ask(client, "extract_reduce")
        self.assertNotEqual(client.last_extraction_model, "backup-model")

    async def test_it_returns_once_the_main_endpoint_is_back(self) -> None:
        client = self.client(**BACKUP)
        await self.ask(client)
        self.clock = 301.0
        self.assertEqual(await self.ask(client), ["main", "backup"])  # one try is enough to see it is still down
        self.clock = 602.0
        self.down.clear()
        self.assertEqual(await self.ask(client), ["main"])
        self.assertEqual(len(self.notices), 2)
        self.assertIn("已切换到备用端点", self.notices[0])
        self.assertIn("已切回", self.notices[1])

    async def test_a_bad_key_also_moves_to_the_backup(self) -> None:
        self.status = 401
        self.assertEqual(await self.ask(self.client(**BACKUP)), ["main", "backup"])

    async def test_with_both_down_the_hub_pauses(self) -> None:
        self.down.add("backup.example.com")
        with self.assertRaises(TransientLLMError):
            await self.ask(self.client(**BACKUP))
        self.assertGreater(self.limiter.cooldown_remaining_sec(), 0)

    async def test_extras_do_not_switch_endpoints(self) -> None:
        client = self.client(**BACKUP)
        with self.assertRaises(TransientLLMError):
            await self.ask(client, "html_translate")
        self.assertEqual(self.notices, [])


class LocalModelTests(unittest.TestCase):
    def test_private_http_needs_to_be_asked_for(self) -> None:
        for url in ("http://localhost:11434/v1", "http://192.168.1.5:8000/v1", "http://ollama:11434/v1", "http://nas.lan/v1"):
            with self.assertRaises(ValidationError):
                _settings(LLM_BASE_URL=url)
            self.assertEqual(_settings(LLM_BASE_URL=url, LLM_ALLOW_PRIVATE_HTTP=True).LLM_BASE_URL, url)

    def test_public_http_is_always_refused(self) -> None:
        for url in ("http://api.example.com/v1", "http://8.8.8.8/v1", "http://169.254.169.254/v1", "http://0.0.0.0/v1", "ftp://localhost/v1"):
            with self.assertRaises(ValidationError):
                _settings(LLM_BASE_URL=url, LLM_ALLOW_PRIVATE_HTTP=True)
            with self.assertRaises(ValidationError):
                _settings(**{**BACKUP, "LLM_FALLBACK_BASE_URL": url}, LLM_ALLOW_PRIVATE_HTTP=True)

    def test_a_half_filled_backup_is_refused_and_its_key_is_a_secret(self) -> None:
        with self.assertRaises(ValidationError):
            _settings(LLM_FALLBACK_BASE_URL="https://backup.example.com/v1")
        self.assertIn("sk-backup-key-123", _settings(**BACKUP).secret_values())


class DryRunTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.db = IntelDatabase(":memory:")
        await self.db.init()
        self.addAsyncCleanup(self.db.close)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    async def _tables(self) -> dict[str, Any]:
        async with self.db.read_conn() as conn:
            names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            return {
                name: [tuple(row) for row in conn.execute(f"SELECT * FROM {name}")]
                for name in names if name not in {"llm_usage_logs", "sqlite_sequence"} and not name.startswith("intel_fts")}

    async def test_nothing_is_sent_or_stored(self) -> None:
        llm = ScriptedLLM({
            "digest_select": EveningSelectionPlan(stories=[EveningStoryPlanItem(topic="finance", entry_ids=[1], headline_hint="甲")]),
            "digest_dossier": EveningStoryDossier(headline="甲稿", verified_facts="甲事实。", perspectives="立场。")})
        digest_repo, tg = DigestRepo(self.db), AsyncMock()
        tg.get_username.return_value = ""
        service = BriefingService(
            llm_client=llm, intel_repo=FakeIntelRepo({"finance": [_entry(1, "finance")]}), digest_repo=digest_repo,
            markdown_archive=MarkdownArchive(self.root), telegram_client=tg, ops_notifier=None,
            settings=SimpleNamespace(TELEGRAM_CHAT_ID=1, INTEL_FONTS_DIR=None, INTEL_ARCHIVE_DIR=self.root),  # type: ignore[arg-type]
            pipeline_config=PipelineConfig(html_embed_fonts=False), story_repo=StoryRepo(self.db))
        before = await self._tables()
        report = await dry_run(service, digest_repo, "pm")
        self.assertIn("甲稿", report)
        self.assertIn("没有发送", report)
        self.assertEqual(await self._tables(), before)
        tg.deliver_digest.assert_not_called()

    async def test_a_quiet_week_can_be_tried_too(self) -> None:
        digest_repo = DigestRepo(self.db)
        service = BriefingService(
            llm_client=None, intel_repo=IntelRepo(self.db), digest_repo=digest_repo, markdown_archive=MarkdownArchive(self.root),
            telegram_client=None, ops_notifier=None,
            settings=SimpleNamespace(TELEGRAM_CHAT_ID=1, INTEL_FONTS_DIR=None, INTEL_ARCHIVE_DIR=self.root),  # type: ignore[arg-type]
            pipeline_config=PipelineConfig(), story_repo=StoryRepo(self.db), now_ms_fn=now_utc_ms)
        before = await self._tables()
        self.assertIn("没有达到", await dry_run(service, digest_repo, "weekly"))
        self.assertEqual(await self._tables(), before)


class DoctorTests(unittest.IsolatedAsyncioTestCase):
    def test_a_wrong_setting_is_named_without_its_value(self) -> None:
        def broken() -> EnvSettings:
            return _settings(LLM_BASE_URL="http://api.example.com/v1", INTEL_API_PORT="secret-port", TELEGRAM_CHAT_ID="abc")

        with patch.object(doctor, "load_settings", broken):
            _, _, findings = doctor.check_config()
        text = "\n".join(map(str, findings))
        self.assertIn(".env 的 INTEL_API_PORT", text)
        self.assertIn(".env 的 TELEGRAM_CHAT_ID", text)
        self.assertNotIn("secret-port", text)

    async def test_models_say_which_key_is_wrong(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "backup.example.com":
                return httpx.Response(401, text="bad key sk-backup-key-123")
            return httpx.Response(200, json={})

        findings = await doctor.check_models(_settings(**BACKUP), transport=httpx.MockTransport(handler))
        self.assertEqual([finding.level for finding in findings], ["ok", "bad"])
        self.assertIn("LLM_FALLBACK_API_KEY", findings[1].fix)
        self.assertNotIn("sk-backup-key-123", str(findings[1]))

    async def test_model_check_sends_the_session_header_a_relay_asks_for(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200 if request.headers.get("X-Session") else 400, json={})

        for header, level in (("X-Session", "ok"), ("", "bad")):
            findings = await doctor.check_models(
                _settings(LLM_SESSION_HEADER=header), transport=httpx.MockTransport(handler))
            self.assertEqual(findings[0].level, level)

    async def test_telegram_explains_a_chat_that_was_never_opened(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/getMe"):
                return httpx.Response(200, json={"ok": True, "result": {"username": "intel_test_bot"}})
            return httpx.Response(400, json={"ok": False})

        findings = await doctor.check_telegram(_settings(), transport=httpx.MockTransport(handler))
        self.assertEqual(findings[0].level, "bad")
        self.assertIn("https://t.me/intel_test_bot", findings[0].fix)

    async def test_a_dead_source_is_a_warning_with_a_way_out(self) -> None:
        sources = [
            SourceConfig.model_validate({
                "source_id": name, "source_type": "rss", "url": f"https://{name}.example.com/feed", "topic": "finance"})
            for name in ("alive", "dead")]

        async def preview(source: SourceConfig, *, limit: int) -> list[Any]:
            if source.source_id == "dead":
                raise FetchError("HTTP 404")
            return []

        found = await doctor.check_sources(SimpleNamespace(preview=preview), AppConfig(sources=sources))
        self.assertIn("1/2", found[0].what)
        self.assertEqual((found[1].level, "/sources off dead" in found[1].fix), ("warn", True))

    def test_storage_reports_missing_fonts_as_a_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = _settings(
                INTEL_DB_PATH=Path(tmp) / "hub.db", INTEL_ARCHIVE_DIR=Path(tmp) / "archives", INTEL_FONTS_DIR=Path(tmp) / "none")
            levels = [finding.level for finding in doctor.check_storage(settings)]
        self.assertEqual(levels[:2], ["ok", "ok"])
        self.assertEqual(levels[-1], "warn")


if __name__ == "__main__":
    unittest.main()
