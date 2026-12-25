"""SQL of the filtered and searched list of intel entries (L1)."""

from __future__ import annotations

from typing import Any

from src.common.entity_ids import canonical_entity_id
from src.storage.db._fts_query import _append_like_clauses, _quote_fts_term, _split_query_tokens

_ENTRIES = "FROM intel_entries e JOIN raw_items r ON r.id = e.raw_item_id"
_MATCHES = (
    "FROM intel_fts JOIN intel_entries e ON e.id = intel_fts.rowid "
    "JOIN raw_items r ON r.id = e.raw_item_id"
)


def build_entry_query(
    q: str | None, *, min_score: int, before_id: int | None, **filters: Any,
) -> tuple[str, str, str, list[Any]]:
    """Return the FROM, WHERE and ORDER BY parts with their parameters."""
    fts_terms, short_terms = _split_query_tokens(q or "")
    where_parts: list[str] = ["e.importance_score >= ?"]
    params: list[Any] = [min_score]
    if fts_terms:
        where_parts.append("intel_fts MATCH ?")
        params.append(" ".join(_quote_fts_term(t) for t in fts_terms))
    _append_like_clauses(short_terms, where_parts, params)
    _append_structured_filters(where_parts, params, **filters)
    order_sql = "e.published_at_ms DESC"
    if fts_terms:
        order_sql = f"bm25(intel_fts, 2.0, 1.5, 1.0, 1.5) ASC, {order_sql}"
    if before_id is not None:
        where_parts.append("e.id < ?")
        params.append(before_id)
        order_sql = "e.id DESC"
    return _MATCHES if fts_terms else _ENTRIES, " AND ".join(where_parts), order_sql, params


def _append_structured_filters(
    where_parts: list[str],
    params: list[Any],
    *,
    topic: str | None,
    canonical_id: str | None,
    entity_type: str | None,
    since_ms: int | None,
    until_ms: int | None,
) -> None:
    if topic:
        where_parts.append("e.topic = ?")
        params.append(topic)
    if since_ms is not None:
        where_parts.append("e.published_at_ms >= ?")
        params.append(since_ms)
    if until_ms is not None:
        where_parts.append("e.published_at_ms <= ?")
        params.append(until_ms)
    if canonical_id or entity_type:
        sub_parts: list[str] = ["ie.intel_entry_id = e.id"]
        if canonical_id:
            sub_parts.append("ie.canonical_id = ?")
            params.append(canonical_entity_id(canonical_id))
        if entity_type:
            sub_parts.append("ie.entity_type = ?")
            params.append(entity_type.strip().upper())
        where_parts.append(f"EXISTS (SELECT 1 FROM item_entities ie WHERE {' AND '.join(sub_parts)})")
