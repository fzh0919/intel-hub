"""Shared Pydantic v2 DTOs and enums across L0-L5."""

from __future__ import annotations

from typing import Any, Literal

from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator

from src.common.topics import TOPIC_FALLBACK, TopicType
from src.common.visual_schemas import EveningVisualBlocks

RawStatus = Literal["PENDING", "TRIAGED", "EXTRACTED", "REJECTED", "FAILED"]
StanceType = Literal["BULLISH", "BEARISH", "NEUTRAL", "MIXED", "INFO"]
EntityType = Literal["TICKER", "COMPANY", "MACRO", "TECH", "TOPIC"]
SourceType = Literal[
    "android_wechat",
    "android_x",
    "manual_clip",
    "rss",
    "youtube",
    "reddit",
    "hn",
    "github_rising",
    "url",
]
StageName = Literal[
    "html_translate",
    "triage",
    "extract_map",
    "extract_reduce",
    "extract",
    "morning_brief",
    "morning_plan",
    "digest_select",
    "digest_dossier",
    "digest_brief",
    "digest",
    "weekly_meta",
    "qa",
    "photo_curate",
]
DigestStatus = Literal["SYNTHESIZED", "SENT", "FAILED"]
DigestEdition = Literal["morning", "evening"]


class IngestItemRequest(BaseModel):
    """Single item payload matching INTERNAL_API_CONTRACT.md POST /api/v1/ingest."""

    source_type: SourceType
    source_id: str = Field(..., min_length=1, max_length=120)
    external_id: str | None = Field(default=None, max_length=256)
    url: str | None = Field(default=None, max_length=2048)
    title: str | None = Field(default=None, max_length=300)
    author: str | None = Field(default=None, max_length=120)
    topic_hint: TopicType | None = None
    published_at_ms: int | None = Field(default=None, ge=0)
    published_at_estimated: bool = False
    text: str = Field(..., min_length=50, max_length=200_000)

    @model_validator(mode="after")
    def _require_url_or_external_id(self) -> IngestItemRequest:
        has_url = bool(self.url and self.url.strip())
        has_ext = bool(self.external_id and self.external_id.strip())
        if not (has_url or has_ext):
            raise ValueError("Either 'url' or 'external_id' is required")
        body = self.text.strip()
        if len(body) < 50:
            raise ValueError("text must contain at least 50 non-whitespace characters")
        if not self.title or not self.title.strip():
            lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
            self.title = (lines[0] if lines else body)[:120]
        return self


class IngestBatchRequest(BaseModel):
    """Batch ingestion payload (max 50 items)."""

    items: list[IngestItemRequest] = Field(..., min_length=1, max_length=50)


class TriageResult(BaseModel):
    """Stage 1 triage LLM structured response."""

    keep: bool
    importance_score: int = Field(..., ge=1, le=10)
    topic: TopicType
    reason: str = Field(..., min_length=1, max_length=400)


class TriageBatchResult(BaseModel):
    """Answer for several items at once; each entry is validated on its own."""

    items: list[Any] = Field(default_factory=list)


class EntityExtraction(BaseModel):
    """Candidate entity emitted by Stage 2 extraction."""

    entity_type: EntityType
    name: str = Field(..., min_length=1, max_length=120)
    canonical_hint: str | None = Field(default=None, max_length=64)
    sentiment: StanceType = "NEUTRAL"
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)


class IntelExtractionResult(BaseModel):
    """Stage 2 structured extraction result."""

    topic: TopicType
    importance_score: int = Field(..., ge=1, le=10)
    stance: StanceType
    title_zh: str = Field(..., min_length=1, max_length=200)
    summary_zh: str = Field(..., min_length=1, max_length=4000)
    key_claims: list[str] = Field(default_factory=list, max_length=12)
    entities: list[EntityExtraction] = Field(default_factory=list, max_length=20)
    catalysts: list[str] = Field(default_factory=list, max_length=10)
    quotes: list[str] = Field(default_factory=list, max_length=8)


class MapChunkResult(BaseModel):
    """Stage 2 map step intermediate result for >24k char documents."""

    stance: StanceType = "INFO"
    key_claims: list[str] = Field(default_factory=list, max_length=10)
    entities: list[EntityExtraction] = Field(default_factory=list, max_length=15)
    catalysts: list[str] = Field(default_factory=list, max_length=8)
    quotes: list[str] = Field(default_factory=list, max_length=5)


class DigestStory(BaseModel):
    """Single cross-source story cluster inside Stage 3 topic synthesis."""

    headline: str = Field(..., min_length=1, max_length=160)
    consensus: str = Field(..., min_length=1, max_length=1200)
    controversy: str = Field(default="", max_length=1200)
    leads: str = Field(default="", max_length=1200)
    entry_ids: list[int] = Field(default_factory=list)


class DigestTopicSynthesis(BaseModel):
    """Stage 3 per-topic synthesis JSON."""

    topic: TopicType
    stories: list[DigestStory] = Field(default_factory=list, max_length=15)


class MorningItem(BaseModel):
    """One scannable story inside a Morning Brief topic section."""

    story_code: str = Field(..., min_length=2, max_length=12)
    topic: TopicType
    headline: str = Field(..., min_length=1, max_length=160)
    brief: str = Field(..., min_length=1, max_length=1500)
    entry_ids: list[int] = Field(default_factory=list, max_length=10)
    storyline_key: str = Field(default="", max_length=80)
    follow_up_of: str = Field(default="", max_length=60)
    major_turn: bool = False

    @field_validator("follow_up_of", mode="before")
    @classmethod
    def _truncate_follow_up_of(cls, value: Any) -> Any:
        return value[:60] if isinstance(value, str) else value


class MorningPlanItem(BaseModel):
    """One story assigned by the cross-topic morning planner."""

    topic: TopicType
    entry_ids: list[int] = Field(default_factory=list, max_length=10)
    headline_hint: str = Field(..., min_length=1, max_length=160)
    storyline_key: str = Field(default="", max_length=80)
    follow_up_of: str = Field(default="", max_length=60)
    major_turn: bool = False

    @field_validator("headline_hint", mode="before")
    @classmethod
    def _truncate_headline_hint(cls, value: Any) -> Any:
        return value[:160] if isinstance(value, str) else value

    @field_validator("storyline_key", mode="before")
    @classmethod
    def _truncate_storyline_key(cls, value: Any) -> Any:
        return value[:80] if isinstance(value, str) else value

    @field_validator("follow_up_of", mode="before")
    @classmethod
    def _truncate_follow_up_of(cls, value: Any) -> Any:
        return value[:60] if isinstance(value, str) else value

    @field_validator("entry_ids", mode="before")
    @classmethod
    def _truncate_entry_ids(cls, value: Any) -> Any:
        return list(value)[:10] if isinstance(value, (list, tuple, range)) else value


class MorningPlan(BaseModel):
    """Cross-topic morning briefing plan (truncated to 30 stories, not rejected)."""

    stories: list[MorningPlanItem] = Field(default_factory=list, max_length=30)

    @field_validator("stories", mode="before")
    @classmethod
    def _truncate_stories(cls, value: Any) -> Any:
        return list(value)[:30] if isinstance(value, (list, tuple)) else value


class MorningSectionSummary(BaseModel):
    """Per-topic Morning Brief overview plus its story items."""

    topic: TopicType
    overview: str = Field(..., min_length=1, max_length=1500)
    items: list[MorningItem] = Field(default_factory=list, max_length=6)


class MorningBriefResult(BaseModel):
    """Stage 3A Morning Brief structured output."""

    sections: list[MorningSectionSummary] = Field(default_factory=list, max_length=5)


class EveningStoryPlanItem(BaseModel):
    """One selected Evening Digest story before 3-way enrichment."""

    topic: TopicType
    headline_hint: str = Field(..., min_length=1, max_length=160)
    entry_ids: list[int] = Field(default_factory=list, max_length=10)
    storyline_key: str = Field(default="", max_length=80)
    upgraded_from_morning: bool = False
    is_github_spotlight: bool = False
    fact_query: str = Field(default="", max_length=240)
    community_query: str = Field(default="", max_length=240)
    expert_query: str = Field(default="", max_length=240)
    tier: Literal["deep", "brief"] = "deep"
    follow_up_of: str = Field(default="", max_length=60)
    major_turn: bool = False
    rule_only: bool = Field(default=False, exclude=True)  # set by code (selection fallback), never by the LLM

    @field_validator("headline_hint", mode="before")
    @classmethod
    def _truncate_headline_hint(cls, value: Any) -> Any:
        return value[:160] if isinstance(value, str) else value

    @field_validator("storyline_key", mode="before")
    @classmethod
    def _truncate_storyline_key(cls, value: Any) -> Any:
        return value[:80] if isinstance(value, str) else value

    @field_validator("follow_up_of", mode="before")
    @classmethod
    def _truncate_follow_up_of(cls, value: Any) -> Any:
        return value[:60] if isinstance(value, str) else value

    @field_validator("fact_query", "community_query", "expert_query", mode="before")
    @classmethod
    def _truncate_queries(cls, value: Any) -> Any:
        return value[:240] if isinstance(value, str) else value

    @field_validator("entry_ids", mode="before")
    @classmethod
    def _truncate_entry_ids(cls, value: Any) -> Any:
        return list(value)[:10] if isinstance(value, (list, tuple, range)) else value


class EveningSelectionPlan(BaseModel):
    """Stage 3A evening story selection and Tavily query planning output."""

    stories: list[EveningStoryPlanItem] = Field(default_factory=list, max_length=30)
    quiet_reason: str = Field(default="", max_length=300)

    @field_validator("quiet_reason", mode="before")
    @classmethod
    def _truncate_quiet_reason(cls, value: Any) -> Any:
        return "" if value is None else value[:300] if isinstance(value, str) else value


class EveningStoryDossier(BaseModel):
    """Stage 3C per-story 3-layer unbiased deep synthesis."""

    headline: str = Field(..., min_length=1, max_length=160)
    verified_facts: str = Field(..., min_length=1, max_length=2500)
    perspectives: str = Field(..., min_length=1, max_length=2500)
    community_and_experts: str = Field(default="", max_length=2000)
    storyline_key: str = Field(default="", max_length=80)
    key_source_urls: list[str] = Field(default_factory=list, max_length=6)
    visual_blocks: EveningVisualBlocks | None = None


class BriefStorySummary(BaseModel):
    """Stage 3B-lite: condensed <=5 sentence brief reusing extracted summaries."""

    headline: str = Field(..., min_length=1, max_length=120)
    brief: str = Field(..., min_length=1, max_length=900)  # prompt 要求 <=5 句；900 为宽松上限，不做截断


class WeeklyChange(BaseModel):
    """One thing that is different from a week ago."""

    text: str = Field(..., min_length=1, max_length=400)
    sources: list[str] = Field(default_factory=list, max_length=6)


class WeeklyThread(BaseModel):
    """One of the week's main lines, told across several days."""

    topic: TopicType
    title: str = Field(..., min_length=1, max_length=120)
    story: str = Field(..., min_length=1, max_length=2500)
    judgement: str = Field(default="", max_length=500)
    sources: list[str] = Field(default_factory=list, max_length=8)


class WeeklyCheck(BaseModel):
    """What became of something the previous review said."""

    statement: str = Field(..., max_length=8)
    verdict: Literal["right", "wrong", "open"] = "open"
    note: str = Field(default="", max_length=400)
    sources: list[str] = Field(default_factory=list, max_length=6)


class WeeklyOutlook(BaseModel):
    """Something to watch next week, worded so that it can be checked afterwards."""

    text: str = Field(..., min_length=1, max_length=300)
    by: str = Field(default="", max_length=40)


class WeeklyReview(BaseModel):
    """The weekly review: what changed, three main lines, last week's mistakes and what to watch."""

    headline: str = Field(..., min_length=1, max_length=200)
    changed: list[WeeklyChange] = Field(default_factory=list, max_length=8)
    threads: list[WeeklyThread] = Field(default_factory=list, max_length=6)
    checks: list[WeeklyCheck] = Field(default_factory=list, max_length=20)
    outlook: list[WeeklyOutlook] = Field(default_factory=list, max_length=8)


class QaCitation(BaseModel):
    """Grounded local archive citation for /ask."""

    intel_id: int
    title_zh: str
    published_at_uk: str
    url: str | None = None


class WebCitation(BaseModel):
    """Grounded real-time web search citation for /ask."""

    web_id: int
    title: str
    url: str
    published_date: str | None = None

    @field_validator("url")
    @classmethod
    def _require_http_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("web citation url must be an absolute http(s) URL")
        return value


class QaAnswerResult(BaseModel):
    """On-demand /ask grounded answer."""

    answer_zh: str = Field(..., min_length=1, max_length=12000)
    citations: list[QaCitation] = Field(default_factory=list, max_length=8)
    web_citations: list[WebCitation] = Field(default_factory=list, max_length=5)
    enough_evidence: bool = True
    missing_zh: str = Field(default="", max_length=600)

    @field_validator("missing_zh", mode="before")
    @classmethod
    def _truncate_missing(cls, value: Any) -> Any:
        return "" if value is None else value[:600] if isinstance(value, str) else value

    @model_validator(mode="before")
    @classmethod
    def _drop_invalid_web_citations(cls, data: Any) -> Any:
        """Drop malformed web citations instead of failing the whole answer."""
        if isinstance(data, dict) and isinstance(data.get("web_citations"), list):
            cleaned = []
            for item in data["web_citations"]:
                if not isinstance(item, dict):
                    continue
                parsed = urlparse(str(item.get("url") or ""))
                if parsed.scheme in {"http", "https"} and parsed.netloc:
                    cleaned.append(item)
            return {**data, "web_citations": cleaned}
        return data


class NormalizedEntity(BaseModel):
    """Resolved entity persisted in item_entities."""

    entity_type: EntityType
    canonical_id: str
    display_name: str
    sentiment: StanceType = "NEUTRAL"
    confidence: float = 0.8


class CollectedItem(BaseModel):
    """Normalized pure-text item emitted by L2 collectors."""

    source_type: SourceType
    source_id: str
    external_id: str | None = None
    url: str | None = None
    title: str
    author: str | None = None
    topic_hint: TopicType = TOPIC_FALLBACK
    published_at_ms: int
    published_at_estimated: bool = False
    raw_text: str


class SourceHealthRecord(BaseModel):
    """L2/L1 observability view of a configured source."""

    source_id: str
    source_type: str
    last_attempt_at_ms: int | None = None
    last_success_at_ms: int | None = None
    consecutive_failures: int = 0
    cooldown_until_ms: int | None = None
    last_error: str | None = None
    items_ingested_total: int = 0
