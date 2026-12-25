"""Repository for story-aware digest_stories rows used by morning/evening briefs (L1)."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections import Counter
from collections.abc import Sequence
from typing import Any

from src.common.topics import TOPIC_FALLBACK
from src.common.time_utils import now_utc_ms
from src.storage.db.core import IntelDatabase
from src.storage.db.entity_repo import EntityRepo

logger = logging.getLogger(__name__)


def _json_list(raw: Any) -> list[Any]:
    if raw is None:
        return []
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _coerce_entry_ids(raw: Any) -> list[int]:
    out: list[int] = []
    for item in raw if isinstance(raw, list) else []:
        try:
            value = int(item)
        except (TypeError, ValueError):
            continue
        if value not in out:
            out.append(value)
    return out


def _coerce_web_sources(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict) and item.get("url"):
            out.append(dict(item))
    return out


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _tier(value: Any) -> str:
    tier = str(value or "deep").strip().lower()
    return tier if tier in ("deep", "brief") else "deep"


def _json_dict(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _visual_blocks_json(raw: Any) -> str:
    """Serialize visual_blocks (dict or Pydantic model) as a JSON object string."""
    if hasattr(raw, "model_dump"):
        raw = raw.model_dump()
    try:
        return json.dumps(raw or {}, ensure_ascii=False)
    except (TypeError, ValueError):
        logger.warning("Dropped unserializable visual_blocks payload; storing empty object")
        return "{}"


def hydrate_story(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["entry_ids"] = _coerce_entry_ids(_json_list(row["entry_ids_json"]))
    data["web_sources"] = _coerce_web_sources(_json_list(row["web_sources_json"]))
    data["upgraded_from_morning"] = bool(row["upgraded_from_morning"])
    data["enrichment_stats"] = _json_dict(row["enrichment_stats_json"])
    visual_raw = row["visual_blocks_json"] if "visual_blocks_json" in row.keys() else None
    data["visual_blocks"] = _json_dict(visual_raw)
    data["tier"] = _tier(row["tier"]) if "tier" in row.keys() else "deep"
    data["fact_query"] = _text(row["fact_query"])
    data["community_query"] = _text(row["community_query"])
    data["expert_query"] = _text(row["expert_query"])
    data["follow_up_of"] = _text(row["follow_up_of"]) if "follow_up_of" in row.keys() else ""
    data["major_turn"] = bool(row["major_turn"]) if "major_turn" in row.keys() else False
    return data


class StoryRepo:
    """Async repository over digest_stories keyed by (run_key, story_code)."""

    def __init__(self, db: IntelDatabase) -> None:
        self.db = db

    async def replace_run_stories(
        self,
        run_key: str,
        uk_date: str,
        edition: str,
        stories: list[dict[str, Any]],
        *,
        created_at_ms: int | None = None,
    ) -> int:
        """Atomically replace every story row for one digest run; returns inserted count."""
        now_ms = created_at_ms if created_at_ms is not None else now_utc_ms()
        deduped: dict[str, dict[str, Any]] = {}
        for story in stories:
            code = str(story.get("story_code") or "").strip().upper()
            if code:
                deduped[code] = story
        async with self.db.write_tx() as conn:
            conn.execute("DELETE FROM digest_stories WHERE run_key = ?", (run_key,))
            for code, story in deduped.items():
                conn.execute(
                    """
                    INSERT INTO digest_stories (
                        run_key, uk_date, edition, story_code, topic, storyline_key,
                        headline, facts_text, perspectives_text, community_text,
                        fact_query, community_query, expert_query, enrichment_stats_json,
                        entry_ids_json, web_sources_json, visual_blocks_json, tier,
                        upgraded_from_morning, follow_up_of, major_turn, created_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_key,
                        uk_date,
                        edition,
                        code,
                        str(story.get("topic") or TOPIC_FALLBACK),
                        str(story.get("storyline_key") or "")[:80],
                        str(story.get("headline") or "")[:160],
                        str(story.get("facts_text") or story.get("verified_facts") or ""),
                        str(story.get("perspectives_text") or story.get("perspectives") or ""),
                        str(story.get("community_text") or story.get("community_and_experts") or ""),
                        str(story.get("fact_query") or "")[:240],
                        str(story.get("community_query") or "")[:240],
                        str(story.get("expert_query") or "")[:240],
                        json.dumps(story.get("enrichment_stats") or {}, ensure_ascii=False),
                        json.dumps(_coerce_entry_ids(story.get("entry_ids")), ensure_ascii=False),
                        json.dumps(_coerce_web_sources(story.get("web_sources")), ensure_ascii=False),
                        _visual_blocks_json(story.get("visual_blocks")),
                        _tier(story.get("tier")),
                        int(bool(story.get("upgraded_from_morning"))),
                        str(story.get("follow_up_of") or "")[:60],
                        int(bool(story.get("major_turn"))),
                        now_ms,
                    ),
                )
        return len(deduped)

    async def get_story_by_code(
        self, story_code: str, *, uk_date: str | None = None
    ) -> dict[str, Any] | None:
        """Fetch a story by case-insensitive code; newest created row wins when uk_date omitted."""
        code = story_code.strip().upper()
        if not code:
            return None
        sql = "SELECT * FROM digest_stories WHERE UPPER(story_code) = ?"
        params: list[Any] = [code]
        if uk_date is not None:
            sql += " AND uk_date = ?"
            params.append(uk_date)
        sql += " ORDER BY created_at_ms DESC, id DESC LIMIT 1"
        async with self.db.read_conn() as conn:
            row = conn.execute(sql, params).fetchone()
        return hydrate_story(row) if row else None

    async def list_stories_for_run(self, run_key: str) -> list[dict[str, Any]]:
        """Return all stories for one run_key ordered by numeric story code (E1, E2, ...)."""
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM digest_stories
                WHERE run_key = ?
                ORDER BY CAST(SUBSTR(story_code, 2) AS INTEGER), story_code
                """,
                (run_key,),
            ).fetchall()
        return [hydrate_story(row) for row in rows]

    async def list_latest_day(self) -> list[dict[str, Any]]:
        """Return all stories of the latest day that has any, newest issue first."""
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM digest_stories
                WHERE uk_date = (SELECT MAX(uk_date) FROM digest_stories)
                ORDER BY run_key DESC, CAST(SUBSTR(story_code, 2) AS INTEGER), story_code
                """
            ).fetchall()
        return [hydrate_story(row) for row in rows]

    async def get_story_by_ref(self, ref: str) -> dict[str, Any] | None:
        """Fetch a hydrated story by its `<run_key>:<story_code>` reference."""
        run_key, sep, code = ref.strip().partition(":")
        cleaned = code.strip().upper()
        if not sep or not run_key.strip() or not cleaned:
            return None
        async with self.db.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM digest_stories WHERE run_key = ? AND UPPER(story_code) = ? LIMIT 1",
                (run_key.strip(), cleaned),
            ).fetchone()
        return hydrate_story(row) if row else None

    async def list_storyline(self, story: dict[str, Any], *, limit: int = 20) -> list[dict[str, Any]]:
        """Return the reports of one storyline around a story, oldest first, the story included."""
        async with self.db.read_conn() as conn:
            rows = conn.execute(
                """
                WITH RECURSIVE chain(ref) AS (
                    SELECT ?
                    UNION
                    SELECT s.follow_up_of FROM digest_stories s JOIN chain ON s.run_key || ':' || s.story_code = chain.ref
                    WHERE s.follow_up_of <> ''
                    UNION
                    SELECT s.run_key || ':' || s.story_code FROM digest_stories s JOIN chain ON s.follow_up_of = chain.ref
                    LIMIT 100
                )
                SELECT * FROM digest_stories
                WHERE run_key || ':' || story_code IN (SELECT ref FROM chain)
                   OR (storyline_key <> '' AND storyline_key = ? COLLATE NOCASE
                       AND uk_date BETWEEN date(?, '-60 days') AND date(?, '+60 days'))
                ORDER BY uk_date DESC, created_at_ms DESC LIMIT ?
                """,
                (f"{story['run_key']}:{story['story_code']}", str(story.get("storyline_key") or ""),
                 story["uk_date"], story["uk_date"], limit),
            ).fetchall()
        return [hydrate_story(row) for row in reversed(rows)]

    async def build_reported_memory(
        self,
        run_keys: Sequence[str],
        entity_repo: EntityRepo | None = None,
        *,
        facts_chars: int = 200,
        top_entities: int = 6,
    ) -> list[dict[str, Any]]:
        """Build the reported-story memory for given run keys (refs, 200-char facts, top entities)."""
        entities_reader = entity_repo if entity_repo is not None else EntityRepo(self.db)
        memory: list[dict[str, Any]] = []
        by_run = {run_key: await self.list_stories_for_run(run_key) for run_key in run_keys}
        entity_map = await entities_reader.list_entities_for_entries(
            [entry_id for stories in by_run.values() for story in stories for entry_id in story["entry_ids"]])
        for run_key, stories in by_run.items():
            for story in stories:
                entities = self._top_story_entities(story["entry_ids"], entity_map, top_entities)
                memory.append(
                    {
                        "ref": f"{run_key}:{story['story_code']}",
                        "run_key": run_key,
                        "story_code": story["story_code"],
                        "topic": story["topic"],
                        "headline": story["headline"],
                        "facts_text": _text(story.get("facts_text"))[: max(0, int(facts_chars))],
                        "storyline_key": story.get("storyline_key") or "",
                        "entities": entities,
                        "entry_ids": list(story.get("entry_ids") or []),
                        "tier": story.get("tier") or "deep",
                        "follow_up_of": story.get("follow_up_of") or "",
                        "major_turn": bool(story.get("major_turn")),
                        "created_at_ms": int(story.get("created_at_ms") or 0),
                    }
                )
        return memory

    @staticmethod
    def _top_story_entities(
        entry_ids: Sequence[int],
        entity_map: dict[int, list[dict[str, Any]]],
        top_n: int,
    ) -> list[str]:
        counts: Counter[str] = Counter()
        display: dict[str, str] = {}
        for entry_id in entry_ids:
            seen_in_entry: set[str] = set()
            for entity in entity_map.get(int(entry_id), []):
                name = str(entity.get("display_name") or entity.get("canonical_id") or "").strip()
                key = name.lower()
                if not key or key in seen_in_entry:
                    continue
                seen_in_entry.add(key)
                counts[key] += 1
                display.setdefault(key, name)
        ranked = sorted(counts, key=lambda key: (-counts[key], key))
        return [display[key] for key in ranked[: max(0, int(top_n))]]

    async def list_recent_stories(
        self,
        *,
        since_ms: int,
        edition: str | None = "evening",
        limit: int = 100,
        tier: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent stories created since since_ms, optionally filtered by edition/tier."""
        sql = "SELECT * FROM digest_stories WHERE created_at_ms >= ?"
        params: list[Any] = [int(since_ms)]
        if edition is not None:
            sql += " AND edition = ?"
            params.append(edition)
        if tier:
            sql += " AND tier = ?"
            params.append(tier)
        sql += " ORDER BY created_at_ms DESC, id DESC LIMIT ?"
        params.append(max(1, min(1000, int(limit))))
        async with self.db.read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [hydrate_story(row) for row in rows]
