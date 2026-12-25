"""Hybrid trigram and LIKE search behind /ask and /find (L1 internal)."""

from __future__ import annotations

import sqlite3
from typing import Any

from src.storage.db._fts_query import _append_like_clauses, _quote_fts_term, _split_query_tokens

_COLUMNS = "e.*, r.source_type, r.source_id, r.author, r.url, r.published_at_estimated"
_BM25 = "bm25(intel_fts, 2.0, 1.5, 1.0, 1.5)"
_FROM_FTS = (
    "FROM intel_fts JOIN intel_entries e ON e.id = intel_fts.rowid JOIN raw_items r ON r.id = e.raw_item_id"
)
_FROM_ENTRIES = "FROM intel_entries e JOIN raw_items r ON r.id = e.raw_item_id"


def _match_all(
    conn: sqlite3.Connection, fts_terms: list[str], short_terms: list[str], period: str,
    period_params: list[Any], limit: int,
) -> list[sqlite3.Row]:
    where: list[str] = []
    params: list[Any] = []
    if fts_terms:
        where.append("intel_fts MATCH ?")
        params.append(" ".join(_quote_fts_term(term) for term in fts_terms))
    _append_like_clauses(short_terms, where, params)
    score = _BM25 if fts_terms else "0.0"
    source = _FROM_FTS if fts_terms else _FROM_ENTRIES
    return conn.execute(
        f"SELECT {_COLUMNS}, {score} AS bm25_score {source} WHERE {' AND '.join(where)}{period} "
        "ORDER BY bm25_score ASC, e.published_at_ms DESC LIMIT ?",
        [*params, *period_params, limit],
    ).fetchall()


def _match_any(
    conn: sqlite3.Connection, fts_terms: list[str], short_terms: list[str], period: str,
    period_params: list[Any], limit: int,
) -> list[sqlite3.Row]:
    merged: dict[int, sqlite3.Row] = {}
    if fts_terms:
        rows = conn.execute(
            f"SELECT {_COLUMNS}, {_BM25} AS bm25_score {_FROM_FTS} WHERE intel_fts MATCH ?{period} "
            "ORDER BY bm25_score ASC, e.published_at_ms DESC LIMIT ?",
            [" OR ".join(_quote_fts_term(term) for term in fts_terms), *period_params, limit],
        )
        merged.update((int(row["id"]), row) for row in rows)
    if short_terms and len(merged) < limit:
        clauses: list[str] = []
        params: list[Any] = []
        _append_like_clauses(short_terms, clauses, params)
        rows = conn.execute(
            f"SELECT {_COLUMNS}, 0.0 AS bm25_score {_FROM_ENTRIES} WHERE ({' OR '.join(clauses)}){period} "
            "ORDER BY e.published_at_ms DESC LIMIT ?",
            [*params, *period_params, limit],
        )
        for row in rows:
            merged.setdefault(int(row["id"]), row)
    return list(merged.values())[:limit]


def _period_clause(since_ms: int | None, until_ms: int | None) -> tuple[str, list[Any]]:
    clause, params = "", []
    if since_ms is not None:
        clause += " AND e.published_at_ms >= ?"
        params.append(since_ms)
    if until_ms is not None:
        clause += " AND e.published_at_ms < ?"
        params.append(until_ms)
    return clause, params


def search_overlap(
    conn: sqlite3.Connection, words: list[str], *, min_matches: int, limit: int,
    since_ms: int | None = None, until_ms: int | None = None,
) -> list[sqlite3.Row]:
    """Find entries that contain at least ``min_matches`` of the words, most matches first.

    This reads the whole period, so it is only meant for questions that found nothing otherwise.
    """
    period, period_params = _period_clause(since_ms, until_ms)
    count = " + ".join("(instr(body, ?) > 0)" for _ in words)
    return conn.execute(
        f"SELECT * FROM (SELECT {_COLUMNS}, 0.0 AS bm25_score, "
        f"lower(e.title_zh || ' ' || e.summary_zh || ' ' || e.entities_text) AS body {_FROM_ENTRIES} WHERE 1=1{period}) "
        f"WHERE ({count}) >= ? ORDER BY ({count}) DESC, published_at_ms DESC LIMIT ?",
        [*period_params, *words, min_matches, *words, limit],
    ).fetchall()


def search_entries(
    conn: sqlite3.Connection, query: str, *, limit: int, since_ms: int | None = None, until_ms: int | None = None
) -> list[sqlite3.Row]:
    """Match all terms, or any of them when nothing matches all; best matches first."""
    fts_terms, short_terms = _split_query_tokens(query, expand_cjk_phrases=True)
    if not fts_terms and not short_terms:
        return []
    period, period_params = _period_clause(since_ms, until_ms)
    rows = _match_all(conn, fts_terms, short_terms, period, period_params, limit)
    if rows or len(fts_terms) + len(short_terms) <= 1:
        return rows
    return _match_any(conn, fts_terms, short_terms, period, period_params, limit)
