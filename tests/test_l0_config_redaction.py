"""Offline L0 tests for EnvSettings security invariants, AppConfig, and redaction."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from src.config import AppConfig, EnvSettings, PeakWindowConfig, SourceConfig, load_app_config
from src.redaction import redact_text


def _valid_env(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "LLM_API_KEY": "sk-test-secret-123456",
        "LLM_BASE_URL": "https://llm.example.com/v1",
        "LLM_MODEL": "test-model",
        "TELEGRAM_BOT_TOKEN": "123456:ABC-DEF-test-token",
        "TELEGRAM_CHAT_ID": 123456789,
        "INTEL_INGEST_TOKEN": "ingest_" + ("a" * 32),
        "INTEL_READ_TOKEN": "read_" + ("b" * 32),
    }
    base.update(overrides)
    return base


class TestConfigAndRedaction(unittest.TestCase):
    def test_fail_closed_tokens(self) -> None:
        ok = EnvSettings(_env_file=None, **_valid_env())
        self.assertEqual(ok.RAW_TEXT_RETENTION_DAYS, 7)
        self.assertEqual(ok.LLM_DAILY_REQUEST_BUDGET, 5000)

        with self.assertRaises(ValidationError):
            PeakWindowConfig(start_hour_utc=10, end_hour_utc=6, weekdays_only=True)

        with self.assertRaises(ValidationError):
            EnvSettings(_env_file=None, **_valid_env(INTEL_READ_TOKEN="ingest_" + ("a" * 32)))

        with self.assertRaises(ValidationError):
            EnvSettings(_env_file=None, **_valid_env(INTEL_INGEST_TOKEN="replace_with_long_random_ingest_token"))

    def test_llm_endpoint_rules(self) -> None:
        ok = EnvSettings(_env_file=None, **_valid_env(LLM_BASE_URL="https://any-host.example.org/v1/"))
        self.assertEqual(ok.LLM_BASE_URL, "https://any-host.example.org/v1")
        for bad in (
            "http://llm.example.com/v1",
            "https://llm.example.com@evil.example/v1",
            "https://203.0.113.7/v1",
            "https://[2001:db8::1]/v1",
            "https:///v1",
        ):
            with self.subTest(url=bad), self.assertRaises(ValidationError):
                EnvSettings(_env_file=None, **_valid_env(LLM_BASE_URL=bad))

    def test_session_header_must_be_a_bare_header_name(self) -> None:
        ok = EnvSettings(_env_file=None, **_valid_env(LLM_SESSION_HEADER=" x-session-id "))
        self.assertEqual(ok.LLM_SESSION_HEADER, "x-session-id")
        for bad in ("bad header", "x-session-id:", "x\nInjected"):
            with self.subTest(header=bad), self.assertRaises(ValidationError):
                EnvSettings(_env_file=None, **_valid_env(LLM_SESSION_HEADER=bad))

    def test_tavily_keys_parsing(self) -> None:
        s = EnvSettings(
            _env_file=None,
            **_valid_env(TAVILY_API_KEYS=" tvly-a, tvly-b ,,tvly-a, your_tavily_key ,tvly-c"),
        )
        self.assertEqual(s.tavily_api_keys(), ("tvly-a", "tvly-b", "tvly-c"))
        self.assertTrue(set(s.tavily_api_keys()) <= set(s.secret_values()))
        self.assertEqual(EnvSettings(_env_file=None, **_valid_env(TAVILY_API_KEYS="")).tavily_api_keys(), ())

    def test_llm_settings_are_required(self) -> None:
        for name in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL"):
            env = _valid_env()
            del env[name]
            with self.subTest(missing=name), patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ValidationError):
                    EnvSettings(_env_file=None, **env)
        with self.assertRaises(ValidationError):
            EnvSettings(_env_file=None, **_valid_env(LLM_MODEL="   "))

    def test_load_app_config_and_alias_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.yaml"
            cfg_path.write_text(
                "entity_aliases:\n"
                "  Nvidia:\n"
                "    entity_type: TICKER\n"
                "    canonical_id: NVDA\n"
                "    display_name: NVIDIA\n",
                encoding="utf-8",
            )
            cfg = load_app_config(cfg_path)
            lookup = cfg.build_alias_lookup()
            self.assertEqual(lookup["nvidia"].canonical_id, "NVDA")

    def test_load_app_config_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(FileNotFoundError, "config.example.yaml"):
                load_app_config(Path(tmp) / "config.yaml")
            as_dir = Path(tmp) / "as_dir.yaml"
            as_dir.mkdir()
            with self.assertRaisesRegex(IsADirectoryError, "Delete the directory"):
                load_app_config(as_dir)

    def test_source_config_required_fields_and_unique_ids(self) -> None:
        with self.assertRaises(ValidationError):
            SourceConfig(source_id="rss_bad", source_type="rss", enabled=True)
        with self.assertRaises(ValidationError):
            SourceConfig(source_id="yt_bad", source_type="youtube", enabled=True)
        with self.assertRaises(ValidationError):
            SourceConfig(source_id="reddit_bad", source_type="reddit", enabled=True)

        self.assertIsNotNone(SourceConfig(source_id="yt_template", source_type="youtube", enabled=False))
        self.assertIsNotNone(
            SourceConfig(source_id="yt_ok", source_type="youtube", enabled=True, channel_id="UC123")
        )
        self.assertIsNotNone(
            SourceConfig(source_id="reddit_ok", source_type="reddit", enabled=True, subreddit="LocalLLaMA")
        )

        with self.assertRaises(ValidationError):
            AppConfig(
                sources=[
                    SourceConfig(source_id="dup", source_type="rss", url="https://a.example/feed"),
                    SourceConfig(source_id="dup", source_type="rss", url="https://b.example/feed"),
                ]
            )

    def test_redact_text(self) -> None:
        raw = (
            "Authorization: Bearer super_secret_token_99999 "
            "https://api.telegram.org/bot12345:SECRET/getUpdates?api_key=abc123456"
        )
        masked = redact_text(raw, secrets=("super_secret_token_99999",))
        self.assertNotIn("super_secret_token_99999", masked)
        self.assertNotIn("12345:SECRET", masked)
        self.assertNotIn("abc123456", masked)
        self.assertIn("[REDACTED]", masked)


if __name__ == "__main__":
    unittest.main()
