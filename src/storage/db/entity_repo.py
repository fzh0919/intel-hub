"""Repository for entity timeline queries (L1)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from src.common.entity_ids import canonical_entity_id
from src.common.time_utils import now_utc_ms
from src.storage.db.core import IntelDatabase


class EntityRepo:
    """Async repository for normalized entity timeline lookups."""

    def __init__(self, db: IntelDatabase) -> None:
        self.db = db

    async def list_entities_for_entries(
        self, entry_ids: Sequence[int]
    ) -> dict[int, list[dict[str, Any]]]:
        """Batch-read item_entities rows for entry ids, ordered by confidence descending."""
        ordered = list(dict.fromkeys(int(eid) for eid in entry_ids))
        result: dict[int, list[dict[str, Any]]] = {eid: [] for eid in ordered}
        if not ordered:
            return result
        placeholders = ",".join("?" for _ in ordered)
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT intel_entry_id, entity_type, canonical_id, display_name, sentiment, confidence
                FROM item_entities
                WHERE intel_entry_id IN ({placeholders})
                ORDER BY confidence DESC, canonical_id ASC
                """,
                ordered,
            ).fetchall()
        for row in rows:
            result[int(row["intel_entry_id"])].append(
                {
                    "entity_type": row["entity_type"],
                    "canonical_id": row["canonical_id"],
                    "display_name": row["display_name"],
                    "sentiment": row["sentiment"],
                    "confidence": float(row["confidence"]),
                }
            )
        return result

    async def get_entity_timeline(
        self,
        canonical_id: str,
        *,
        days: int = 30,
        min_score: int = 6,
        limit: int = 30,
        now_ms: int | None = None,
    ) -> dict[str, Any] | None:
        """Return chronological stance breakdown and entries for a normalized entity."""
        canon = canonical_entity_id(canonical_id)
        if not canon:
            return None
        ref_ms = now_ms if now_ms is not None else now_utc_ms()
        cutoff_ms = ref_ms - days * 86_400_000

        async with self.db.read_conn() as conn:
            meta = conn.execute(
                """
                SELECT entity_type, display_name
                FROM item_entities
                WHERE canonical_id = ?
                ORDER BY published_at_ms DESC
                LIMIT 1
                """,
                (canon,),
            ).fetchone()
            if meta is None:
                return None

            stance_breakdown = self._query_breakdown(conn, canon, min_score, cutoff_ms)
            entry_rows = self._query_entries(conn, canon, min_score, cutoff_ms, limit)

        return {
            "canonical_id": canon,
            "entity_type": meta["entity_type"],
            "display_name": meta["display_name"],
            "window_days": days,
            "stance_breakdown": stance_breakdown,
            "entries": [self._row_to_entry(row) for row in entry_rows],
        }

    @staticmethod
    def _query_breakdown(conn: Any, canon: str, min_score: int, cutoff_ms: int) -> dict[str, int]:
        rows = conn.execute(
            """
            SELECT stance, COUNT(*) AS cnt
            FROM item_entities
            WHERE canonical_id = ? AND importance_score >= ? AND published_at_ms >= ?
            GROUP BY stance
            """,
            (canon, min_score, cutoff_ms),
        ).fetchall()
        return {str(r["stance"]): int(r["cnt"]) for r in rows}

    @staticmethod
    def _query_entries(conn: Any, canon: str, min_score: int, cutoff_ms: int, limit: int) -> list[Any]:
        return conn.execute(
            """
            SELECT ie.intel_entry_id AS intel_id, ie.published_at_ms, ie.importance_score,
                   ie.stance, ie.sentiment AS entity_sentiment, e.title_zh, e.summary_zh,
                   e.key_claims_json, r.source_type, r.author, r.url, r.published_at_estimated
            FROM item_entities ie
            JOIN intel_entries e ON e.id = ie.intel_entry_id
            JOIN raw_items r ON r.id = e.raw_item_id
            WHERE ie.canonical_id = ? AND ie.importance_score >= ? AND ie.published_at_ms >= ?
            ORDER BY ie.published_at_ms DESC
            LIMIT ?
            """,
            (canon, min_score, cutoff_ms, limit),
        ).fetchall()

    @staticmethod
    def _row_to_entry(row: Any) -> dict[str, Any]:
        return {
            "intel_id": int(row["intel_id"]),
            "published_at_ms": int(row["published_at_ms"]),
            "published_at_estimated": bool(row["published_at_estimated"]),
            "importance_score": int(row["importance_score"]),
            "stance": row["stance"],
            "entity_sentiment": row["entity_sentiment"],
            "title_zh": row["title_zh"],
            "summary_zh": row["summary_zh"],
            "key_claims": json.loads(row["key_claims_json"]),
            "source_type": row["source_type"],
            "author": row["author"],
            "url": row["url"],
        }
