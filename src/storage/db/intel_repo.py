"""Repository for distilled intel_entries and trigram+LIKE search (L1)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from src.common.entity_ids import canonical_entity_id
from src.common.schemas import IntelExtractionResult, NormalizedEntity
from src.common.time_utils import now_utc_ms
from src.storage.db._fts_query import (
    _CJK_STOP_RE,
    _append_like_clauses,
    _escape_like,
    _expand_cjk_ngrams,
    _quote_fts_term,
    _split_query_tokens,
)
from src.storage.db.core import IntelDatabase


def _build_entities_text(entities: list[NormalizedEntity]) -> str:
    seen: list[str] = []
    for ent in entities:
        for val in (ent.canonical_id, ent.display_name):
            if val and val not in seen:
                seen.append(val)
    return " ".join(seen)


def _dedup_entities(entities: list[NormalizedEntity]) -> list[NormalizedEntity]:
    best: dict[tuple[str, str], NormalizedEntity] = {}
    for ent in entities:
        key = (ent.entity_type, ent.canonical_id)
        prev = best.get(key)
        if prev is None or ent.confidence > prev.confidence:
            best[key] = ent
    return list(best.values())


def _hydrate_entry(row: sqlite3.Row, entities: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "raw_item_id": int(row["raw_item_id"]),
        "topic": row["topic"],
        "importance_score": int(row["importance_score"]),
        "stance": row["stance"],
        "title_zh": row["title_zh"],
        "summary_zh": row["summary_zh"],
        "key_claims": json.loads(row["key_claims_json"]),
        "catalysts": json.loads(row["catalysts_json"]),
        "quotes": json.loads(row["quotes_json"]),
        "entities_text": row["entities_text"],
        "story_cluster_key": row["story_cluster_key"],
        "model_name": row["model_name"],
        "prompt_version": row["prompt_version"],
        "digest_id": row["digest_id"],
        "source_type": row["source_type"],
        "source_id": row["source_id"],
        "author": row["author"],
        "url": row["url"],
        "published_at_ms": int(row["published_at_ms"]),
        "published_at_estimated": bool(row["published_at_estimated"]),
        "extracted_at_ms": int(row["extracted_at_ms"]),
        "entities": entities,
    }


def _load_entities_map(conn: sqlite3.Connection, entry_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    if not entry_ids:
        return {}
    placeholders = ",".join("?" for _ in entry_ids)
    rows = conn.execute(
        f"""
        SELECT intel_entry_id, entity_type, canonical_id, display_name, sentiment, confidence
        FROM item_entities
        WHERE intel_entry_id IN ({placeholders})
        ORDER BY confidence DESC, canonical_id ASC
        """,
        entry_ids,
    ).fetchall()
    result: dict[int, list[dict[str, Any]]] = {eid: [] for eid in entry_ids}
    for row in rows:
        result[int(row["intel_entry_id"])].append({
            "entity_type": row["entity_type"],
            "canonical_id": row["canonical_id"],
            "display_name": row["display_name"],
            "sentiment": row["sentiment"],
            "confidence": float(row["confidence"]),
        })
    return result


class IntelRepo:
    """Async repository over intel_entries, intel_fts, and item_entities."""

    def __init__(self, db: IntelDatabase) -> None:
        self.db = db

    async def insert_extraction(
        self,
        *,
        raw_item_id: int,
        extraction: IntelExtractionResult,
        entities: list[NormalizedEntity],
        model_name: str,
        prompt_version: str,
        published_at_ms: int,
        extracted_at_ms: int,
        story_cluster_key: str | None = None,
    ) -> int:
        """Atomically persist intel_entries, item_entities, and mark raw_item EXTRACTED."""
        deduped = _dedup_entities(entities)
        entities_text = _build_entities_text(deduped)
        async with self.db.write_tx() as conn:
            existing = conn.execute(
                "SELECT id FROM intel_entries WHERE raw_item_id = ? AND prompt_version = ? LIMIT 1",
                (raw_item_id, prompt_version),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    "UPDATE raw_items SET status = 'EXTRACTED', error_msg = NULL WHERE id = ?",
                    (raw_item_id,),
                )
                return int(existing["id"])
            entry_id = self._insert_intel_row(
                conn,
                raw_item_id=raw_item_id,
                extraction=extraction,
                entities_text=entities_text,
                story_cluster_key=story_cluster_key,
                model_name=model_name,
                prompt_version=prompt_version,
                published_at_ms=published_at_ms,
                extracted_at_ms=extracted_at_ms,
            )
            self._insert_entity_rows(
                conn, entry_id, deduped, extraction.importance_score, extraction.stance, published_at_ms
            )
            conn.execute(
                "UPDATE raw_items SET status = 'EXTRACTED', error_msg = NULL WHERE id = ?",
                (raw_item_id,),
            )
        return entry_id

    @staticmethod
    def _insert_intel_row(
        conn: sqlite3.Connection,
        *,
        raw_item_id: int,
        extraction: IntelExtractionResult,
        entities_text: str,
        story_cluster_key: str | None,
        model_name: str,
        prompt_version: str,
        published_at_ms: int,
        extracted_at_ms: int,
    ) -> int:
        cur = conn.execute(
            """
            INSERT INTO intel_entries (
                raw_item_id, topic, importance_score, stance, title_zh, summary_zh,
                key_claims_json, catalysts_json, quotes_json, entities_text,
                story_cluster_key, model_name, prompt_version, published_at_ms, extracted_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                raw_item_id,
                extraction.topic,
                extraction.importance_score,
                extraction.stance,
                extraction.title_zh,
                extraction.summary_zh,
                json.dumps(extraction.key_claims, ensure_ascii=False),
                json.dumps(extraction.catalysts, ensure_ascii=False),
                json.dumps(extraction.quotes, ensure_ascii=False),
                entities_text,
                story_cluster_key,
                model_name,
                prompt_version,
                published_at_ms,
                extracted_at_ms,
            ),
        )
        assert cur.lastrowid is not None
        return int(cur.lastrowid)

    @staticmethod
    def _insert_entity_rows(
        conn: sqlite3.Connection,
        entry_id: int,
        entities: list[NormalizedEntity],
        importance_score: int,
        stance: str,
        published_at_ms: int,
    ) -> None:
        if not entities:
            return
        conn.executemany(
            """
            INSERT INTO item_entities (
                intel_entry_id, entity_type, canonical_id, display_name,
                sentiment, confidence, importance_score, stance, published_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    entry_id,
                    ent.entity_type,
                    ent.canonical_id,
                    ent.display_name,
                    ent.sentiment,
                    ent.confidence,
                    importance_score,
                    stance,
                    published_at_ms,
                )
                for ent in entities
            ],
        )

    async def query_intel(
        self,
        *,
        topic: str | None = None,
        canonical_id: str | None = None,
        entity_type: str | None = None,
        q: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
        min_score: int = 1,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[int, list[dict]]:
        """Query intel_entries with structured filters and hybrid trigram+LIKE search."""
        fts_terms, short_terms = _split_query_tokens(q or "")
        from_clause = (
            "FROM intel_fts JOIN intel_entries e ON e.id = intel_fts.rowid "
            "JOIN raw_items r ON r.id = e.raw_item_id"
            if fts_terms
            else "FROM intel_entries e JOIN raw_items r ON r.id = e.raw_item_id"
        )
        where_parts: list[str] = ["e.importance_score >= ?"]
        params: list[Any] = [min_score]

        if fts_terms:
            where_parts.append("intel_fts MATCH ?")
            params.append(" ".join(_quote_fts_term(t) for t in fts_terms))
        _append_like_clauses(short_terms, where_parts, params)

        self._append_structured_filters(
            where_parts, params, topic=topic, canonical_id=canonical_id,
            entity_type=entity_type, since_ms=since_ms, until_ms=until_ms,
        )
        where_sql = " AND ".join(where_parts)
        order_sql = "bm25(intel_fts, 2.0, 1.5, 1.0, 1.5) ASC, e.published_at_ms DESC" if fts_terms else "e.published_at_ms DESC"

        async with self.db.read_conn() as conn:
            total_row = conn.execute(f"SELECT COUNT(*) AS cnt {from_clause} WHERE {where_sql}", params).fetchone()
            total = int(total_row["cnt"]) if total_row else 0
            rows = conn.execute(
                f"""
                SELECT e.*, r.source_type, r.source_id, r.author, r.url, r.published_at_estimated
                {from_clause}
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            entities_map = _load_entities_map(conn, [int(row["id"]) for row in rows])
        return total, [_hydrate_entry(row, entities_map.get(int(row["id"]), [])) for row in rows]

    def _append_structured_filters(
        self,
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

    async def search_fts_or_like(self, query: str, limit: int = 30) -> list[dict]:
        """Search intel_fts (trigram) with <3-char LIKE fallback and OR expansion for /ask."""
        fts_terms, short_terms = _split_query_tokens(query, expand_cjk_phrases=True)
        if not fts_terms and not short_terms:
            return []
        async with self.db.read_conn() as conn:
            hits = self._run_ask_and_query(conn, fts_terms, short_terms, limit)
            if hits or (len(fts_terms) + len(short_terms) <= 1):
                return hits
            return self._run_ask_or_query(conn, fts_terms, short_terms, limit)

    def _run_ask_and_query(
        self, conn: sqlite3.Connection, fts_terms: list[str], short_terms: list[str], limit: int
    ) -> list[dict]:
        params: list[Any] = []
        where_parts: list[str] = []
        if fts_terms:
            where_parts.append("intel_fts MATCH ?")
            params.append(" ".join(_quote_fts_term(t) for t in fts_terms))
            from_sql = "FROM intel_fts JOIN intel_entries e ON e.id = intel_fts.rowid JOIN raw_items r ON r.id = e.raw_item_id"
            bm25_expr = "bm25(intel_fts, 2.0, 1.5, 1.0, 1.5)"
            order_sql = f"{bm25_expr} ASC, e.published_at_ms DESC"
        else:
            from_sql = "FROM intel_entries e JOIN raw_items r ON r.id = e.raw_item_id"
            bm25_expr = "0.0"
            order_sql = "e.published_at_ms DESC"
        _append_like_clauses(short_terms, where_parts, params)
        rows = conn.execute(
            f"SELECT e.*, r.source_type, r.source_id, r.author, r.url, r.published_at_estimated, "
            f"{bm25_expr} AS bm25_score {from_sql} WHERE {' AND '.join(where_parts)} ORDER BY {order_sql} LIMIT ?",
            [*params, limit],
        ).fetchall()
        return self._rows_to_ask_dicts(conn, rows)

    def _run_ask_or_query(
        self, conn: sqlite3.Connection, fts_terms: list[str], short_terms: list[str], limit: int
    ) -> list[dict]:
        merged: dict[int, dict] = {}
        if fts_terms:
            rows = conn.execute(
                "SELECT e.*, r.source_type, r.source_id, r.author, r.url, r.published_at_estimated, "
                "bm25(intel_fts, 2.0, 1.5, 1.0, 1.5) AS bm25_score FROM intel_fts "
                "JOIN intel_entries e ON e.id = intel_fts.rowid JOIN raw_items r ON r.id = e.raw_item_id "
                "WHERE intel_fts MATCH ? ORDER BY bm25_score ASC, e.published_at_ms DESC LIMIT ?",
                (" OR ".join(_quote_fts_term(t) for t in fts_terms), limit),
            ).fetchall()
            for item in self._rows_to_ask_dicts(conn, rows):
                merged[item["id"]] = item
        if short_terms:
            or_clauses: list[str] = []
            params: list[Any] = []
            _append_like_clauses(short_terms, or_clauses, params)
            rows = conn.execute(
                f"SELECT e.*, r.source_type, r.source_id, r.author, r.url, r.published_at_estimated, "
                f"0.0 AS bm25_score FROM intel_entries e JOIN raw_items r ON r.id = e.raw_item_id "
                f"WHERE {' OR '.join(or_clauses)} ORDER BY e.published_at_ms DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
            for item in self._rows_to_ask_dicts(conn, rows):
                merged.setdefault(item["id"], item)
        return list(merged.values())[:limit]

    def _rows_to_ask_dicts(self, conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[dict]:
        entities_map = _load_entities_map(conn, [int(r["id"]) for r in rows])
        out: list[dict] = []
        for row in rows:
            item = _hydrate_entry(row, entities_map.get(int(row["id"]), []))
            item["bm25_score"] = float(row["bm25_score"])
            out.append(item)
        return out

    @staticmethod
    def _exclude_sources_clause(exclude_source_ids: tuple[str, ...]) -> tuple[str, tuple[str, ...]]:
        excluded = tuple(sorted({str(sid).strip() for sid in exclude_source_ids if str(sid).strip()}))
        if not excluded:
            return "", ()
        return f" AND r.source_id NOT IN ({','.join('?' for _ in excluded)})", excluded

    async def fetch_unassigned_for_digest(
        self,
        min_score: int,
        limit_per_topic: int = 25,
        exclude_source_ids: tuple[str, ...] = (),
        *,
        max_age_ms: int | None = None,
        now_ms: int | None = None,
    ) -> dict[str, list[dict]]:
        """Return unassigned intel_entries (digest_id IS NULL) grouped by topic.

        ``exclude_source_ids`` keeps signal-only sources (research blogs, repo trends) out of
        the brief candidate pool while they stay searchable via /ask and the weekly review.
        ``max_age_ms`` drops entries older than that relative to ``now_ms`` (default: now).
        """
        source_clause, excluded = self._exclude_sources_clause(exclude_source_ids)
        age_clause = ""
        age_params: list[Any] = []
        if max_age_ms is not None:
            if int(max_age_ms) < 0:
                raise ValueError("max_age_ms must be >= 0")
            ref_ms = int(now_ms) if now_ms is not None else now_utc_ms()
            age_clause = " AND e.published_at_ms >= ?"
            age_params.append(ref_ms - int(max_age_ms))
        params: list[Any] = [min_score, *excluded, *age_params, max(1, int(limit_per_topic))]
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM (
                    SELECT e.*, r.source_type, r.source_id, r.author, r.url, r.published_at_estimated,
                           ROW_NUMBER() OVER (
                               PARTITION BY e.topic
                               ORDER BY e.importance_score DESC, e.published_at_ms DESC
                           ) AS rn
                    FROM intel_entries e
                    JOIN raw_items r ON r.id = e.raw_item_id
                    WHERE e.digest_id IS NULL AND e.importance_score >= ?{source_clause}{age_clause}
                )
                WHERE rn <= ?
                ORDER BY importance_score DESC, published_at_ms DESC
                """,
                tuple(params),
            ).fetchall()
            grouped: dict[str, list[sqlite3.Row]] = {}
            selected_ids: list[int] = []
            for row in rows:
                bucket = grouped.setdefault(str(row["topic"]), [])
                if len(bucket) < limit_per_topic:
                    bucket.append(row)
                    selected_ids.append(int(row["id"]))
            entities_map = _load_entities_map(conn, selected_ids)
        return {
            topic: [_hydrate_entry(row, entities_map.get(int(row["id"]), [])) for row in topic_rows]
            for topic, topic_rows in grouped.items()
        }

    async def fetch_recent_by_topic(
        self,
        *,
        since_ms: int,
        min_score: int = 6,
        limit_per_topic: int = 12,
        exclude_source_ids: tuple[str, ...] = (),
        exclude_claimed: bool = False,
    ) -> dict[str, list[dict]]:
        """Return recent high-signal entries per topic; optionally only unclaimed rows."""
        source_clause, excluded = self._exclude_sources_clause(exclude_source_ids)
        claimed_clause = " AND e.digest_id IS NULL" if exclude_claimed else ""
        params: list[Any] = [int(since_ms), int(min_score), *excluded, max(1, int(limit_per_topic))]
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM (
                    SELECT e.*, r.source_type, r.source_id, r.author, r.url, r.published_at_estimated,
                           ROW_NUMBER() OVER (
                               PARTITION BY e.topic
                               ORDER BY e.importance_score DESC, e.published_at_ms DESC
                           ) AS rn
                    FROM intel_entries e
                    JOIN raw_items r ON r.id = e.raw_item_id
                    WHERE e.published_at_ms >= ? AND e.importance_score >= ?{source_clause}{claimed_clause}
                )
                WHERE rn <= ?
                ORDER BY importance_score DESC, published_at_ms DESC
                """,
                tuple(params),
            ).fetchall()
            grouped: dict[str, list[sqlite3.Row]] = {}
            selected_ids: list[int] = []
            for row in rows:
                grouped.setdefault(str(row["topic"]), []).append(row)
                selected_ids.append(int(row["id"]))
            entities_map = _load_entities_map(conn, selected_ids)
        return {
            topic: [_hydrate_entry(row, entities_map.get(int(row["id"]), [])) for row in topic_rows]
            for topic, topic_rows in grouped.items()
        }

    async def get_entries_with_raw(self, intel_ids: list[int]) -> list[dict[str, Any]]:
        """Batch fetch intel entries joined with raw title/raw_text, preserving requested order."""
        ordered_ids = list(dict.fromkeys(int(i) for i in intel_ids))
        if not ordered_ids:
            return []
        placeholders = ",".join("?" for _ in ordered_ids)
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                "SELECT e.*, r.source_type, r.source_id, r.author, r.url, r.published_at_estimated, "
                "r.title AS raw_title, r.raw_text FROM intel_entries e "
                f"JOIN raw_items r ON r.id = e.raw_item_id WHERE e.id IN ({placeholders})",
                ordered_ids,
            ).fetchall()
            entities_map = _load_entities_map(conn, [int(row["id"]) for row in rows])
        by_id: dict[int, dict[str, Any]] = {}
        for row in rows:
            entry_id = int(row["id"])
            item = _hydrate_entry(row, entities_map.get(entry_id, []))
            item["raw_title"] = row["raw_title"] or ""
            item["raw_text"] = row["raw_text"] or ""
            by_id[entry_id] = item
        return [by_id[eid] for eid in ordered_ids if eid in by_id]

    async def fetch_recent_for_weekly(self, since_ms: int, min_score: int = 6, limit: int = 80) -> list[dict]:
        """Return high-signal intel_entries since since_ms for Sunday weekly meta-review."""
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                "SELECT e.*, r.source_type, r.source_id, r.author, r.url, r.published_at_estimated "
                "FROM intel_entries e JOIN raw_items r ON r.id = e.raw_item_id "
                "WHERE e.published_at_ms >= ? AND e.importance_score >= ? "
                "ORDER BY e.importance_score DESC, e.published_at_ms DESC LIMIT ?",
                (since_ms, min_score, limit),
            ).fetchall()
            entities_map = _load_entities_map(conn, [int(row["id"]) for row in rows])
        return [_hydrate_entry(row, entities_map.get(int(row["id"]), [])) for row in rows]

    async def get_entry_with_raw(self, intel_id: int) -> dict[str, Any] | None:
        """Fetch one intel_entry joined with its raw_items.raw_text for /ask #<id>."""
        async with self.db.read_conn() as conn:
            row = conn.execute(
                "SELECT e.*, r.source_type, r.source_id, r.author, r.url, r.published_at_estimated, "
                "r.title AS raw_title, r.raw_text FROM intel_entries e "
                "JOIN raw_items r ON r.id = e.raw_item_id WHERE e.id = ?",
                (intel_id,),
            ).fetchone()
            if row is None:
                return None
            item = _hydrate_entry(row, _load_entities_map(conn, [intel_id]).get(intel_id, []))
            return {**item, "raw_title": row["raw_title"] or "", "raw_text": row["raw_text"] or ""}
