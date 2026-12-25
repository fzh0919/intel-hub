"""What the HTTP API accepts and returns; docs/openapi.json is generated from these models (L5)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.common.topics import TopicType

Edition = Literal["am", "pm"]
_DATE = r"^\d{4}-\d{2}-\d{2}$"


class Reply(BaseModel):
    """Base of every response: an undocumented field is an error, not a surprise for clients."""

    model_config = ConfigDict(extra="forbid")


class Query(BaseModel):
    """Base of query strings. Empty values count as absent; unknown names are ignored."""

    @field_validator("*", mode="before")
    @classmethod
    def _strip(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value


class Page(Query):
    """Paging by key: pass ``next_cursor`` of one page as ``cursor`` of the next."""

    limit: int = Field(default=20, ge=1, le=100)


class KeyPage(Page):
    cursor: int | None = Field(default=None, ge=1, description="next_cursor of the previous page")


# --- Queries --------------------------------------------------------------------------


class IntelFilters(Query):
    topic: TopicType | None = None
    entity: str | None = Field(default=None, description="Entity id, such as NVDA; case does not matter")
    entity_type: Literal["TICKER", "COMPANY", "MACRO", "TECH", "TOPIC"] | None = None
    q: str | None = Field(default=None, max_length=200, description="Keywords")
    since_ms: int | None = Field(default=None, ge=0, description="Published at or after")
    until_ms: int | None = Field(default=None, ge=0, description="Published at or before")
    min_score: int = Field(default=1, ge=1, le=10)

    @field_validator("entity_type", mode="before")
    @classmethod
    def _upper(cls, value: Any) -> Any:
        return value.upper() if isinstance(value, str) else value


class IntelQuery(IntelFilters):
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class EntryQuery(IntelFilters, KeyPage):
    pass


class TimelineQuery(Query):
    days: int = Field(default=30, ge=1, le=180)
    min_score: int = Field(default=6, ge=1, le=10)
    limit: int = Field(default=30, ge=1, le=100)


class LatestDigestQuery(Query):
    uk_date: str | None = Field(
        default=None, pattern=r"^\d{4}-\d{2}-\d{2}(?:-(?:am|pm))?$", description="A date or an issue key; default: the newest")


class DigestQuery(Page):
    cursor: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}(?:-(?:am|pm))?$")
    edition: Edition | None = None
    since_date: str | None = Field(default=None, pattern=_DATE)


class StoryQuery(KeyPage):
    topic: TopicType | None = None
    storyline: str | None = Field(default=None, max_length=80, description="storyline_key of a story")
    since_date: str | None = Field(default=None, pattern=_DATE)


class EventQuery(KeyPage):
    topic: TopicType | None = None
    since_ms: int | None = Field(default=None, ge=0, description="Last report at or after")


class WeeklyQuery(Page):
    cursor: str | None = Field(default=None, pattern=r"^\d{4}-W\d{2}$")


class UsageQuery(Query):
    days: int = Field(default=30, ge=1, le=400)


# --- Entries --------------------------------------------------------------------------


class EntityRef(Reply):
    entity_type: str
    canonical_id: str
    display_name: str
    sentiment: str


class IntelEntry(Reply):
    id: int
    topic: str
    importance_score: int
    stance: str
    title_zh: str
    summary_zh: str
    key_claims: list[str]
    catalysts: list[str]
    entities: list[EntityRef]
    source_type: str
    source_id: str
    author: str | None
    url: str | None
    published_at_ms: int
    published_at_estimated: bool
    extracted_at_ms: int
    prompt_version: str


class IntelPage(Reply):
    total: int
    limit: int
    offset: int
    items: list[IntelEntry]


class EntryPage(Reply):
    items: list[IntelEntry]
    next_cursor: int | None


class TimelineEntry(Reply):
    intel_id: int
    published_at_ms: int
    published_at_estimated: bool
    importance_score: int
    stance: str
    entity_sentiment: str
    title_zh: str
    summary_zh: str
    key_claims: list[str]
    source_type: str
    author: str | None
    url: str | None


class Timeline(Reply):
    canonical_id: str
    entity_type: str
    display_name: str
    window_days: int
    stance_breakdown: dict[str, int]
    entries: list[TimelineEntry]


# --- Briefings ------------------------------------------------------------------------


class IssueSummary(Reply):
    issue_key: str = Field(description="Date and edition, such as 2026-12-24-pm")
    issue_date: str
    edition: Edition | None
    status: str
    item_count: int
    created_at_ms: int
    telegram_sent_at_ms: int | None


class LatestDigest(Reply):
    uk_date: str = Field(description="The issue key; the name is historical")
    issue_date: str
    edition: Edition | None
    status: str
    window_start_ms: int
    window_end_ms: int
    item_count: int
    digest_markdown: str
    created_at_ms: int
    telegram_sent_at_ms: int | None


class WebSource(Reply):
    label: str
    url: str


class Evidence(Reply):
    level: str = Field(description="multiple, single, discussion or unreviewed")
    publishers: list[str]


class Story(Reply):
    id: int
    issue_key: str
    issue_date: str
    edition: Edition
    story_code: str
    topic: str
    tier: str
    storyline_key: str
    headline: str
    facts: str
    perspectives: str
    community: str
    visual_blocks: dict[str, Any] | None
    evidence: Evidence | None
    entry_ids: list[int]
    web_sources: list[WebSource]
    follow_up_of: str
    major_turn: bool
    created_at_ms: int


class Issue(IssueSummary):
    window_start_ms: int
    window_end_ms: int
    digest_markdown: str
    stories: list[Story]


class IssuePage(Reply):
    items: list[IssueSummary]
    next_cursor: str | None


class StoryPage(Reply):
    items: list[Story]
    next_cursor: int | None


# --- Events, weekly reviews, operations -----------------------------------------------


class Event(Reply):
    id: int
    title: str
    topic: str
    first_seen_ms: int
    last_seen_ms: int
    reports: int


class EventReport(Reply):
    intel_id: int
    title_zh: str
    summary_zh: str
    published_at_ms: int
    reprint_of: int | None
    source_id: str
    source_type: str
    url: str | None


class EventDetail(Event):
    entries: list[EventReport]


class EventPage(Reply):
    items: list[Event]
    next_cursor: int | None


class WeeklySummary(Reply):
    week_key: str
    item_count: int
    created_at_ms: int
    telegram_sent_at_ms: int | None


class WeeklyDetail(WeeklySummary):
    review_markdown: str
    review: dict[str, Any] | None = Field(description="Structured content; null for reviews written before 0.9.0")


class WeeklyPage(Reply):
    items: list[WeeklySummary]
    next_cursor: str | None


class SourceHealth(Reply):
    source_id: str
    source_type: str
    last_attempt_at_ms: int | None
    last_success_at_ms: int | None
    consecutive_failures: int
    cooldown_until_ms: int | None
    last_error: str | None
    items_ingested_total: int


class SourceHealthList(Reply):
    items: list[SourceHealth]


class UsageRow(Reply):
    date: str
    stage: str
    model: str
    calls: int
    failures: int
    prompt_tokens: int
    cached_tokens: int
    output_tokens: int


class UsageReport(Reply):
    since_date: str
    items: list[UsageRow]


class Health(Reply):
    status: Literal["ok", "degraded"]
    db_ok: bool
    pending_raw_items: int
    last_digest_date_uk: str | None
    uptime_sec: int


# --- Ingestion ------------------------------------------------------------------------


class IngestCreated(Reply):
    status: Literal["created"]
    raw_item_id: int
    canonical_url_hash: str | None
    content_hash: str


class IngestDuplicate(Reply):
    status: Literal["duplicate"]
    raw_item_id: int
    matched_by: str


class BatchResult(Reply):
    index: int
    status: Literal["created", "duplicate", "error"]
    raw_item_id: int | None = None
    canonical_url_hash: str | None = None
    content_hash: str | None = None
    matched_by: str | None = None
    error: str | None = None


class BatchReply(Reply):
    results: list[BatchResult]


class ErrorDetail(Reply):
    code: str
    message: str


class ErrorReply(Reply):
    error: ErrorDetail
