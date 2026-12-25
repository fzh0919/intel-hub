"""Candidate entries of an issue, grouped by active topic (L4)."""

from __future__ import annotations

from typing import Any

from src.common.topics import ACTIVE_TOPICS


def _by_active_topic(by_topic: dict[str, list[dict[str, Any]]] | None) -> dict[str, list[dict[str, Any]]]:
    data = by_topic or {}
    return {topic: list(data.get(topic) or []) for topic in ACTIVE_TOPICS}


def _cap_per_source(rows: list[dict[str, Any]], cap: int | None, limit: int) -> list[dict[str, Any]]:
    """Two-pass soft per-source cap: first pass respects cap, second backfills to limit."""
    pool = list(rows or [])
    if cap is None or int(cap) <= 0:
        return pool[:limit]
    counts: dict[str, int] = {}
    first: list[dict[str, Any]] = []
    rest: list[dict[str, Any]] = []
    for row in pool:
        sid = str(row.get("source_id") or "")
        if counts.get(sid, 0) < int(cap):
            counts[sid] = counts.get(sid, 0) + 1
            first.append(row)
        else:
            rest.append(row)
    return (first + rest)[:limit]


async def _load_candidate_pool(
    intel_repo: Any, *, digest_min_score: int, pool_per_topic: int,
    exclude_source_ids: tuple[str, ...], source_soft_cap: int | None,
    candidate_max_age_hours: int = 72,
) -> dict[str, list[dict[str, Any]]]:
    """Fetch the per-topic candidate pool, optionally soft-capping rows per source."""
    fetch_limit = pool_per_topic * 2 if source_soft_cap is not None else pool_per_topic
    by_topic = _by_active_topic(await intel_repo.fetch_unassigned_for_digest(
        min_score=digest_min_score, limit_per_topic=fetch_limit,
        exclude_source_ids=exclude_source_ids,
        max_age_ms=int(candidate_max_age_hours) * 3_600_000))
    if source_soft_cap is None:
        return by_topic
    return {t: _cap_per_source(rows, source_soft_cap, pool_per_topic) for t, rows in by_topic.items()}
