"""Application settings (.env) and YAML configuration loader (L0)."""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.common.issue_clock import configure_clock
from src.common.leans import Lean, configure_leans, configure_notes
from src.common.time_utils import DEFAULT_TIME_ZONE
from src.common.topics import DEFAULT_TOPICS, TOPIC_FALLBACK, TopicConfig, check_topics, configure_topics
from src.version import PROMPT_VERSION, USER_AGENT

_PLACEHOLDER_PREFIXES = ("replace_with_", "your_", "changeme", "example_", "placeholder")


def _is_placeholder_secret(value: str) -> bool:
    lowered = value.strip().lower()
    return any(lowered.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES)


_PRIVATE_NAME_SUFFIXES = (".local", ".lan", ".internal", ".home.arpa")


def _ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def _is_private_host(host: str) -> bool:
    """True for addresses that cannot leave the local network: private IPs, container names and local names."""
    address = _ip_literal(host)
    if address is not None:
        return address.is_private and not address.is_unspecified and not address.is_link_local
    return "." not in host or host.lower().endswith(_PRIVATE_NAME_SUFFIXES)


def _checked_llm_url(name: str, value: str, *, allow_private_http: bool) -> str:
    """Return a cleaned model address; plain HTTP and raw IPs pass only for a local model that was asked for."""
    url = value.strip().rstrip("/")
    parsed = urlsplit(url)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{name} must not contain userinfo")
    if not parsed.hostname:
        raise ValueError(f"{name} must include a hostname")
    if allow_private_http and parsed.scheme.lower() in {"http", "https"} and _is_private_host(parsed.hostname):
        return url
    if parsed.scheme.lower() != "https":
        raise ValueError(
            f"{name} must use https:// (plain http is only allowed for a private address with LLM_ALLOW_PRIVATE_HTTP=true)")
    if _ip_literal(parsed.hostname) is not None:
        raise ValueError(f"{name} must use a hostname, not a raw IP address")
    return url


class EnvSettings(BaseSettings):
    """Fail-closed environment settings validated at startup."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    LLM_API_KEY: str = Field(..., min_length=8)
    LLM_BASE_URL: str = Field(..., min_length=1)
    LLM_MODEL: str = Field(..., min_length=1)
    LLM_SYNTHESIS_MODEL: str = ""
    LLM_SESSION_HEADER: str = ""
    LLM_FALLBACK_BASE_URL: str = ""
    LLM_FALLBACK_API_KEY: str = ""
    LLM_FALLBACK_MODEL: str = ""
    LLM_FALLBACK_SYNTHESIS_MODEL: str = ""
    LLM_ALLOW_PRIVATE_HTTP: bool = False

    LLM_MAX_RPM: int = Field(default=30, ge=1, le=600)
    LLM_DAILY_REQUEST_BUDGET: int = Field(default=5000, ge=10)
    LLM_DAILY_TOKEN_BUDGET: int = Field(default=20_000_000, ge=10_000)
    LLM_RESERVED_BUDGET_RATIO: float = Field(default=0.20, ge=0.05, le=0.50)

    TELEGRAM_BOT_TOKEN: str = Field(..., min_length=10)
    TELEGRAM_CHAT_ID: int

    INTEL_API_HOST: str = "0.0.0.0"
    INTEL_API_PORT: int = Field(default=8100, ge=1, le=65535)
    INTEL_INGEST_TOKEN: str = Field(..., min_length=32)
    INTEL_READ_TOKEN: str = Field(..., min_length=32)

    REDDIT_USER_AGENT: str = USER_AGENT
    REDDIT_CLIENT_ID: str = ""
    REDDIT_CLIENT_SECRET: str = ""
    GITHUB_TOKEN: str = ""
    TAVILY_API_KEYS: str = ""
    TAVILY_MONTHLY_KEY_LIMIT: int = Field(default=1000, ge=1, le=100_000)
    OPS_NOTIFY_URL: str = ""
    OPS_NOTIFY_TOKEN: str = ""

    TZ: str = "Europe/London"
    INTEL_DB_PATH: Path = Path("data/intel_hub.db")
    INTEL_ARCHIVE_DIR: Path = Path("data/archives")
    INTEL_FONTS_DIR: Path = Path("assets/fonts")
    INTEL_HEARTBEAT_PATH: Path = Path("/tmp/intel_hub.heartbeat")
    INTEL_CONFIG_PATH: Path = Path("config.yaml")
    RAW_TEXT_RETENTION_DAYS: int = Field(default=7, ge=0, le=3650)

    @field_validator("LLM_API_KEY", "TELEGRAM_BOT_TOKEN", "INTEL_INGEST_TOKEN", "INTEL_READ_TOKEN")
    @classmethod
    def _reject_placeholders(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped or _is_placeholder_secret(stripped):
            raise ValueError("secret value cannot be empty or a placeholder")
        return stripped

    @field_validator("LLM_MODEL")
    @classmethod
    def _reject_blank_model(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("LLM_MODEL cannot be blank")
        return stripped

    @field_validator("LLM_SESSION_HEADER")
    @classmethod
    def _validate_header_name(cls, v: str) -> str:
        stripped = v.strip()
        if stripped and not re.fullmatch(r"[A-Za-z0-9-]+", stripped):
            raise ValueError("LLM_SESSION_HEADER must be a bare HTTP header name")
        return stripped

    @model_validator(mode="after")
    def _validate_security_boundaries(self) -> EnvSettings:
        if self.INTEL_INGEST_TOKEN == self.INTEL_READ_TOKEN:
            raise ValueError("INTEL_INGEST_TOKEN and INTEL_READ_TOKEN must be distinct")

        private = self.LLM_ALLOW_PRIVATE_HTTP
        self.LLM_BASE_URL = _checked_llm_url("LLM_BASE_URL", self.LLM_BASE_URL, allow_private_http=private)
        backup = (self.LLM_FALLBACK_BASE_URL.strip(), self.LLM_FALLBACK_API_KEY.strip(), self.LLM_FALLBACK_MODEL.strip())
        if any(backup):
            if not all(backup) or _is_placeholder_secret(backup[1]):
                raise ValueError(
                    "the backup endpoint needs LLM_FALLBACK_BASE_URL, LLM_FALLBACK_API_KEY and LLM_FALLBACK_MODEL together")
            self.LLM_FALLBACK_BASE_URL = _checked_llm_url("LLM_FALLBACK_BASE_URL", backup[0], allow_private_http=private)
            self.LLM_FALLBACK_API_KEY, self.LLM_FALLBACK_MODEL = backup[1:]
        return self

    def tavily_api_keys(self) -> tuple[str, ...]:
        """Return ordered, deduplicated keys from the comma-separated TAVILY_API_KEYS."""
        keys: list[str] = []
        for part in self.TAVILY_API_KEYS.split(","):
            cleaned = part.strip()
            if cleaned and not _is_placeholder_secret(cleaned) and cleaned not in keys:
                keys.append(cleaned)
        return tuple(keys)

    def secret_values(self) -> tuple[str, ...]:
        """Return active secret strings for redaction filters."""
        return tuple(
            v
            for v in (
                self.LLM_API_KEY,
                self.LLM_FALLBACK_API_KEY,
                self.TELEGRAM_BOT_TOKEN,
                self.INTEL_INGEST_TOKEN,
                self.INTEL_READ_TOKEN,
                self.OPS_NOTIFY_TOKEN,
                self.REDDIT_CLIENT_SECRET,
                self.GITHUB_TOKEN,
                *self.tavily_api_keys(),
            )
            if v
        )


class PeakWindowConfig(BaseModel):
    start_hour_utc: int = Field(..., ge=0, le=23)
    end_hour_utc: int = Field(..., ge=1, le=24)
    weekdays_only: bool = True

    @model_validator(mode="after")
    def _validate_range(self) -> PeakWindowConfig:
        if self.end_hour_utc <= self.start_hour_utc:
            raise ValueError("end_hour_utc must be greater than start_hour_utc")
        return self


class RankingWeights(BaseModel):
    """How much each editor-desk rating counts; only the proportions matter."""

    model_config = ConfigDict(extra="forbid")

    world: float = Field(default=35, ge=0, le=100)
    reader: float = Field(default=25, ge=0, le=100)
    interest: float = Field(default=25, ge=0, le=100)
    novelty: float = Field(default=15, ge=0, le=100)

    @model_validator(mode="after")
    def _require_some_weight(self) -> RankingWeights:
        if not any((self.world, self.reader, self.interest, self.novelty)):
            raise ValueError("ranking weights cannot all be zero")
        return self


class RankingConfig(BaseModel):
    """Who the editor desk ranks for. An empty region or interests leaves that rating out of the score."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reader_region: str = Field(default="", max_length=80)
    interests: str = Field(default="", max_length=300)
    weights: RankingWeights = Field(default_factory=RankingWeights)


class PipelineConfig(BaseModel):
    """Pipeline tuning. Fields ending in ``_uk`` mean local time in ``time_zone``; the name is historical."""

    time_zone: str = DEFAULT_TIME_ZONE
    triage_min_score: int = Field(default=6, ge=1, le=10)
    digest_min_score: int = Field(default=6, ge=1, le=10)
    morning_brief_enabled: bool = True
    html_briefing_enabled: bool = True
    html_embed_fonts: bool = True
    html_bilingual_enabled: bool = True
    html_evening_images_enabled: bool = True
    html_evening_max_photos: int = Field(default=6, ge=0, le=8)
    morning_brief_hour_uk: int = Field(default=7, ge=0, le=23)
    morning_brief_minute_uk: int = Field(default=15, ge=0, le=59)
    morning_window_hours: int = Field(default=16, ge=4, le=48)
    daily_digest_hour_uk: int = Field(default=20, ge=0, le=23)
    daily_digest_minute_uk: int = Field(default=0, ge=0, le=59)
    morning_tavily_budget: int = Field(default=6, ge=0, le=30)
    evening_tavily_budget: int = Field(default=44, ge=0, le=100)
    evening_stories_per_topic_min: int = Field(default=0, ge=0, le=5)
    evening_stories_per_topic_max: int = Field(default=3, ge=1, le=6)
    evening_deep_max_total: int = Field(default=10, ge=4, le=12)
    evening_brief_per_topic_max: int = Field(default=3, ge=1, le=6)
    evening_max_total_stories: int = Field(default=20, ge=4, le=20)
    evening_candidate_max_age_hours: int = Field(default=72, ge=12, le=168)
    morning_max_total_stories: int = Field(default=16, ge=4, le=20)
    morning_source_soft_cap: int = Field(default=4, ge=1, le=10)
    evening_source_soft_cap: int = Field(default=4, ge=1, le=10)
    evening_candidate_pool_per_topic: int = Field(default=40, ge=5, le=100)
    evening_concurrency: int = Field(default=3, ge=1, le=6)
    weekly_review_weekday_uk: int = Field(default=6, ge=0, le=6)
    weekly_review_hour_uk: int = Field(default=21, ge=0, le=23)
    weekly_review_minute_uk: int = Field(default=30, ge=0, le=59)
    prune_hour_uk: int = Field(default=2, ge=0, le=23)
    prune_minute_uk: int = Field(default=15, ge=0, le=59)
    collection_interval_minutes: int = Field(default=60, ge=5, le=1440)
    collection_sweep_interval_minutes: int | None = Field(default=None, ge=1, le=1440)
    max_sources_per_sweep: int = Field(default=0, ge=0, le=100)
    article_extractor: Literal["auto", "builtin"] = "auto"
    triage_request_size: int = Field(default=8, ge=1, le=10)
    event_merging: Literal["off", "shadow", "on"] = "shadow"
    editor_desk: Literal["off", "on"] = "off"
    ranking: RankingConfig = Field(default_factory=RankingConfig)
    worker_poll_seconds: int = Field(default=15, ge=1, le=300)
    worker_peak_poll_seconds: int = Field(default=180, ge=1, le=3600)
    worker_peak_extract_batch: int = Field(default=2, ge=1, le=20)
    worker_peak_triage_batch: int = Field(default=4, ge=1, le=50)
    llm_peak_windows_utc: list[PeakWindowConfig] = Field(default_factory=list)
    worker_reasoning_effort: Literal["none", "minimal", "low", "medium", "high", "max"] | None = None
    synthesis_reasoning_effort: Literal["none", "minimal", "low", "medium", "high", "max"] | None = None
    qa_web_mode: Literal["always", "auto", "off"] = "auto"
    prompt_version: str = PROMPT_VERSION

    @model_validator(mode="before")
    @classmethod
    def _accept_names_without_uk(cls, data: Any) -> Any:
        """Let a schedule field be written without its ``_uk`` suffix, e.g. ``daily_digest_hour``."""
        if not isinstance(data, dict):
            return data
        cleaned: dict[Any, Any] = {}
        for key, value in data.items():
            name = f"{key}_uk" if f"{key}_uk" in cls.model_fields else key
            if name in cleaned or (name != key and name in data):
                raise ValueError(f"set either '{key}' or '{name}', not both")
            cleaned[name] = value
        return cleaned

    @field_validator("editor_desk", mode="before")
    @classmethod
    def _read_yaml_switch(cls, value: Any) -> Any:
        """YAML 1.1 reads a bare ``on`` or ``off`` as a boolean."""
        if isinstance(value, bool):
            return "on" if value else "off"
        return value

    @field_validator("time_zone")
    @classmethod
    def _validate_time_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError(f"unknown time zone '{value}'; use an IANA name such as Europe/Paris") from exc
        return value

    @model_validator(mode="after")
    def _validate_evening_limits(self) -> PipelineConfig:
        if self.evening_stories_per_topic_min > self.evening_stories_per_topic_max:
            raise ValueError(
                "evening_stories_per_topic_min must be <= evening_stories_per_topic_max"
            )
        if self.evening_deep_max_total > self.evening_max_total_stories:
            raise ValueError("evening_deep_max_total must be <= evening_max_total_stories")
        return self


class SourceConfig(BaseModel):
    source_id: str = Field(..., min_length=1, max_length=120)
    source_type: Literal["rss", "youtube", "reddit", "hn", "github_rising"]
    enabled: bool = True
    digest_eligible: bool = True
    topic_hint: str = TOPIC_FALLBACK
    lean: Lean | None = None
    outlet_note: str | None = Field(default=None, max_length=20)
    url: str | None = None
    channel_id: str | None = None
    subreddit: str | None = None
    limit: int = Field(default=15, ge=1, le=50)
    poll_interval_minutes: int | None = Field(default=None, ge=5, le=10080)
    fetch_full_text: bool = False
    allow_metadata_fallback: bool = False
    min_age_minutes: int = Field(default=45, ge=0, le=1440)
    min_comments: int = Field(default=10, ge=0, le=1000)
    min_score: int = Field(default=30, ge=0, le=10000)
    days_back: int = Field(default=7, ge=1, le=90)
    min_stars: int = Field(default=200, ge=10, le=100_000)
    language: str | None = None

    @field_validator("outlet_note", mode="before")
    @classmethod
    def _strip_outlet_note(cls, v: Any) -> Any:
        return v.strip() or None if isinstance(v, str) else v

    @model_validator(mode="after")
    def _validate_required_source_fields(self) -> SourceConfig:
        if not self.enabled:
            return self
        required: dict[str, tuple[str, ...]] = {
            "rss": ("url",),
            "youtube": ("channel_id", "url"),
            "reddit": ("subreddit", "url"),
        }
        fields = required.get(self.source_type)
        if fields and not any(str(getattr(self, f) or "").strip() for f in fields):
            raise ValueError(
                f"source '{self.source_id}' ({self.source_type}) requires one of: {', '.join(fields)}"
            )
        return self


class AliasEntry(BaseModel):
    entity_type: Literal["TICKER", "COMPANY", "MACRO", "TECH", "TOPIC"]
    canonical_id: str = Field(..., min_length=1, max_length=64)
    display_name: str = Field(..., min_length=1, max_length=120)


class AppConfig(BaseModel):
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
    topics: list[TopicConfig] = Field(default_factory=lambda: list(DEFAULT_TOPICS))
    sources: list[SourceConfig] = Field(default_factory=list)
    entity_aliases: dict[str, AliasEntry] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_unique_source_ids(self) -> AppConfig:
        seen: set[str] = set()
        for source in self.sources:
            if source.source_id in seen:
                raise ValueError(f"duplicate source_id: '{source.source_id}'")
            seen.add(source.source_id)
        return self

    @model_validator(mode="after")
    def _validate_topics(self) -> AppConfig:
        check_topics(self.topics)
        if self.pipeline.evening_stories_per_topic_min * len(self.topics) > self.pipeline.evening_deep_max_total:
            raise ValueError("evening_stories_per_topic_min * number of topics must be <= evening_deep_max_total")
        return self

    def activate(self) -> None:
        """Apply the settings every layer reads directly: topics, outlet labels and notes, time zone and briefing times."""
        cfg = self.pipeline
        configure_topics(self.topics)
        configure_leans({source.source_id: source.lean for source in self.sources if source.lean})
        configure_notes({source.source_id: source.outlet_note for source in self.sources if source.outlet_note})
        configure_clock(
            cfg.time_zone,
            morning=(cfg.morning_brief_hour_uk, cfg.morning_brief_minute_uk),
            evening=(cfg.daily_digest_hour_uk, cfg.daily_digest_minute_uk),
        )

    def build_alias_lookup(self) -> dict[str, AliasEntry]:
        """Return lowercase alias -> AliasEntry dictionary for O(1) L3 lookup."""
        return {k.strip().lower(): v for k, v in self.entity_aliases.items() if k.strip()}

    def digest_excluded_source_ids(self) -> tuple[str, ...]:
        """Sources flagged ``digest_eligible: false`` stay out of brief candidate pools."""
        return tuple(s.source_id for s in self.sources if not s.digest_eligible)


def load_app_config(path: Path) -> AppConfig:
    """Load and validate the YAML config; fail closed if it is missing or not a file."""
    if path.is_dir():
        raise IsADirectoryError(
            f"{path} is a directory, not a config file (Docker creates one when the bind source "
            "is missing). Delete the directory, then run: cp config.example.yaml config.yaml"
        )
    if not path.is_file():
        raise FileNotFoundError(
            f"config file not found: {path}. Create it with: cp config.example.yaml config.yaml"
        )
    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return AppConfig.model_validate(raw)


def load_settings() -> EnvSettings:
    """Load EnvSettings from environment and .env."""
    return EnvSettings()  # type: ignore[call-arg]
