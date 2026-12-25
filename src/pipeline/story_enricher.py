"""3-way Tavily enrichment for evening stories and morning headline verification (L4)."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from typing import Any

from src.collectors.http_safe import build_safe_http_client
from src.common.schemas import EveningStoryPlanItem
from src.pipeline.hn_enricher import _QUERY_STOPWORDS, search_hn_story_comments

logger = logging.getLogger(__name__)

_COMMUNITY_DOMAINS = ("reddit.com", "news.ycombinator.com", "lobste.rs", "lesswrong.com")
_NOISE_EXCLUDE_DOMAINS = (
    "facebook.com", "linkedin.com", "youtube.com", "youtu.be",
    "tiktok.com", "instagram.com", "x.com", "twitter.com",
    "threads.net", "tavily.com", "mlq.ai", "pinterest.com",
)
_QUERY_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9]+")


def _is_enabled(web_search: Any | None) -> bool:
    return web_search is not None and bool(getattr(web_search, "enabled", False))


class _CallBudget:
    """Shared, lock-guarded Tavily call counter so concurrent stories never overspend."""

    def __init__(self, limit: int) -> None:
        self.limit = max(0, int(limit))
        self._used = 0
        self._lock = asyncio.Lock()
        self.calls_attempted = 0
        self.calls_succeeded = 0
        self.budget_capped = 0

    async def reserve(self) -> bool:
        async with self._lock:
            if self._used >= self.limit:
                self.budget_capped += 1
                return False
            self._used += 1
            self.calls_attempted += 1
            return True

    def snapshot(self) -> dict[str, Any]:
        return {
            "calls_attempted": self.calls_attempted,
            "calls_succeeded": self.calls_succeeded,
            "budget_capped": self.budget_capped,
        }


async def _bucket_search(
    web_search: Any,
    budget: _CallBudget,
    query: str,
    *,
    max_results: int,
    topic: str,
    days: int | None = None,
    time_range: str | None = None,
    include_domains: tuple[str, ...] | None = None,
    exclude_domains: tuple[str, ...] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Run one budgeted, failure-tolerant Tavily search; return (rows, budget_reserved)."""
    cleaned = (query or "").strip()
    if not cleaned or not await budget.reserve():
        return [], False
    call_kwargs: dict[str, Any] = {"max_results": max_results, "topic": topic}
    if days is not None:
        call_kwargs["days"] = days
    if time_range is not None:
        call_kwargs["time_range"] = time_range
    if include_domains:
        call_kwargs["include_domains"] = include_domains
    if exclude_domains:
        call_kwargs["exclude_domains"] = exclude_domains
    try:
        results, _meta = await web_search.search(cleaned[:240], **call_kwargs)
    except Exception as exc:  # web search is best-effort; digest must still render
        logger.warning("Evening enrichment search failed: %s", type(exc).__name__)
        return [], True
    rows = list(results or [])
    if rows:
        budget.calls_succeeded += 1
    return rows, True


def _simplify_community_query(community_query: str, headline_hint: str) -> str:
    """Extract up to 4 ASCII keyword tokens for a 1-shot community fallback query."""
    tokens: list[str] = []
    seen: set[str] = set()
    for source in (community_query or "", headline_hint or ""):
        for token in _QUERY_TOKEN_RE.findall(source):
            key = token.lower()
            if key in seen or key in _QUERY_STOPWORDS:
                continue
            seen.add(key)
            tokens.append(token)
            if len(tokens) >= 4:
                return " ".join(tokens)
    return " ".join(tokens)


def _merge_unique_by_url(
    rows: list[dict[str, Any]], extra: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Append extra rows whose URLs are not already present in rows."""
    merged = [row for row in rows if isinstance(row, dict)]
    seen = {str(row.get("url") or "") for row in merged}
    for row in extra:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "")
        if url and url in seen:
            continue
        if url:
            seen.add(url)
        merged.append(row)
    return merged


async def _hn_community_hits(
    query: str, hn_client: Any | None, hn_search_fn: Callable[..., Any] | None
) -> list[dict[str, Any]]:
    """Fetch free HN Algolia comment evidence; isolation keeps the digest rendering."""
    if not (query or "").strip():
        return []
    try:
        if hn_search_fn is not None:
            return list(await hn_search_fn(query, client=hn_client) or [])
        return await search_hn_story_comments(query, client=hn_client)
    except Exception as exc:  # free community evidence is best-effort
        logger.warning("HN Algolia community enrichment failed: %s", type(exc).__name__)
        return []


async def _community_bucket(
    web_search: Any,
    budget: _CallBudget,
    item: EveningStoryPlanItem,
    hn_client: Any | None,
    hn_search_fn: Callable[..., Any] | None,
) -> tuple[list[dict[str, Any]], int, int, bool]:
    """Build the community bucket: Tavily (with 1 fallback) merged with free HN comments."""
    tavily_rows, searched = await _bucket_search(
        web_search, budget, item.community_query,
        max_results=4, topic="general", time_range="week", include_domains=_COMMUNITY_DOMAINS,
    )
    base_query = (item.community_query or "").strip()
    fallback_query = ""
    fallback_used = False
    if not tavily_rows and searched:
        fallback_query = _simplify_community_query(item.community_query, item.headline_hint)
        if fallback_query and fallback_query.lower() != base_query.lower():
            tavily_rows, fallback_used = await _bucket_search(
                web_search, budget, fallback_query,
                max_results=4, topic="general", time_range="week",
                include_domains=_COMMUNITY_DOMAINS,
            )
    hn_hits = await _hn_community_hits(base_query or fallback_query, hn_client, hn_search_fn)
    merged = _merge_unique_by_url(tavily_rows, hn_hits)
    return merged, len(tavily_rows), len(hn_hits), fallback_used


async def _enrich_one(
    web_search: Any,
    budget: _CallBudget,
    item: EveningStoryPlanItem,
    active_hn: Any | None,
    hn_search_fn: Callable[..., Any] | None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """Run the fact / community / expert buckets for one story and return its telemetry."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    facts, _ = await _bucket_search(
        web_search, budget, item.fact_query, max_results=4, topic="news", days=3,
        exclude_domains=_NOISE_EXCLUDE_DOMAINS,
    )
    if facts:
        buckets["facts_web"] = facts
    community, tavily_hits, hn_hits, fallback_used = await _community_bucket(
        web_search, budget, item, active_hn, hn_search_fn
    )
    if community:
        buckets["community_web"] = community
    experts, _ = await _bucket_search(
        web_search, budget, item.expert_query, max_results=4, topic="general", time_range="week",
        exclude_domains=_NOISE_EXCLUDE_DOMAINS,
    )
    if experts:
        buckets["expert_web"] = experts
    telemetry = {
        "facts_hits": len(facts),
        "community_tavily_hits": tavily_hits,
        "community_hn_hits": hn_hits,
        "community_fallback_used": fallback_used,
        "expert_hits": len(experts),
    }
    return buckets, telemetry


async def enrich_evening_stories(
    *,
    web_search: Any | None,
    plan_items: list[EveningStoryPlanItem],
    max_total_calls: int = 44,
    concurrency: int = 3,
    on_progress: Callable[[], None] | None = None,
    hn_client: Any | None = None,
    hn_search_fn: Callable[..., Any] | None = None,
) -> tuple[dict[int, dict[str, list[dict[str, Any]]]], dict[str, Any]]:
    """Enrich each planned story with fact / community / expert Tavily buckets under a hard budget."""
    budget = _CallBudget(max_total_calls)
    per_story: dict[int, dict[str, Any]] = {}
    if not _is_enabled(web_search) or budget.limit <= 0 or not plan_items:
        return {}, {**budget.snapshot(), "per_story": per_story}

    enriched: dict[int, dict[str, list[dict[str, Any]]]] = {}
    semaphore = asyncio.Semaphore(max(1, int(concurrency)))

    async def run_one(index: int, item: EveningStoryPlanItem, active_hn: Any | None) -> None:
        async with semaphore:
            buckets, telemetry = await _enrich_one(
                web_search, budget, item, active_hn, hn_search_fn
            )
            if buckets:
                enriched[index] = buckets
            per_story[index] = telemetry
            if on_progress is not None:
                try:
                    on_progress()
                except Exception as exc:  # heartbeat callbacks must never abort enrichment
                    logger.warning("Enrichment progress callback failed: %s", type(exc).__name__)

    async def run_batch(active_hn: Any | None) -> None:
        await asyncio.gather(
            *(run_one(index, item, active_hn) for index, item in enumerate(plan_items))
        )

    if hn_client is not None or hn_search_fn is not None:
        await run_batch(hn_client)
    else:
        async with build_safe_http_client(timeout_sec=8.0) as shared_hn_client:
            await run_batch(shared_hn_client)
    return enriched, {**budget.snapshot(), "per_story": per_story}


async def verify_morning_headlines(
    *,
    web_search: Any | None,
    top_entries: list[dict[str, Any]],
    max_calls: int = 6,
) -> list[dict[str, Any]]:
    """Lightly verify up to max_calls distinct overnight headlines for breaking updates."""
    limit = max(0, int(max_calls))
    if web_search is None or not _is_enabled(web_search) or limit <= 0:
        return []

    headlines: list[str] = []
    seen: set[str] = set()
    for row in top_entries:
        title = str(row.get("title_zh") or row.get("title") or "").strip()
        key = title.lower()
        if not title or key in seen:
            continue
        seen.add(key)
        headlines.append(title[:200])
        if len(headlines) >= limit:
            break

    verified: list[dict[str, Any]] = []
    for headline in headlines:
        results: list[dict[str, Any]] = []
        meta: dict[str, Any] = {"status": "error"}
        try:
            results, meta = await web_search.search(
                headline, max_results=3, topic="news", days=2,
                exclude_domains=_NOISE_EXCLUDE_DOMAINS,
            )
        except Exception as exc:  # headline verification is best-effort only
            logger.warning("Morning headline verification failed: %s", type(exc).__name__)
        verified.append(
            {"headline": headline, "results": list(results or []), "meta": dict(meta or {})}
        )
    return verified
