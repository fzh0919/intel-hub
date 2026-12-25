"""Converting between intel_entries rows and the dictionaries callers use (L1)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from src.common.schemas import NormalizedEntity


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
        "reprint_of": row["reprint_of"],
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
