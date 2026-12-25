"""Evening repetition control: stale filtering, follow-up validation, in-run dedupe (L4)."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from src.common.story_match import entity_tokens, is_same_event, previous_issue_key

logger = logging.getLogger(__name__)

MEMORY_DAYS = 14
MAX_MEMORY_ROWS = 60
# Fallback topic priority: politics > finance > tech_ai > headlines (lower wins).
TOPIC_PRIORITY: dict[str, int] = {"politics": 0, "finance": 1, "tech_ai": 2, "headlines": 3}


def _field(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _with_fields(item: Any, **fields: Any) -> Any:
    if isinstance(item, dict):
        out = dict(item)
        out.update(fields)
        return out
    copy = getattr(item, "model_copy", None)
    return copy(update=fields) if callable(copy) else item


def _entry_rows(entry_ids: Iterable[Any], entries_by_id: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in entry_ids or ():
        try:
            row = entries_by_id.get(int(raw))
        except (TypeError, ValueError):
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _item_entities(item: Any, entries_by_id: dict[int, dict[str, Any]]) -> list[Any]:
    out: list[Any] = []
    for row in _entry_rows(_field(item, "entry_ids", []) or [], entries_by_id):
        out.extend(row.get("entities") or [])
    return out


def _item_signature(item: Any, entries_by_id: dict[int, dict[str, Any]]) -> dict[str, Any]:
    return {
        "headline": str(_field(item, "headline_hint", "") or ""),
        "storyline_key": str(_field(item, "storyline_key", "") or ""),
        "entities": _item_entities(item, entries_by_id),
    }


def _memory_signature(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "headline": str(row.get("headline") or ""),
        "storyline_key": str(row.get("storyline_key") or ""),
        "entities": list(row.get("entities") or []),
    }


async def load_reported_memory(
    story_repo: Any, target_date: str, by_topic: dict[str, list[dict[str, Any]]], *, suffixes: tuple[str, ...] = ("pm",)
) -> list[dict[str, Any]]:
    """Load what the last two weeks of issues reported, as far as it matters for today's candidates."""
    builder = getattr(story_repo, "build_reported_memory", None) if story_repo is not None else None
    if not callable(builder):
        logger.warning("Story repo lacks build_reported_memory; repetition memory is empty")
        return []
    keys = [
        previous_issue_key(target_date, suffix, days_back=days)
        for days in range(1, MEMORY_DAYS + 1) for suffix in suffixes]
    try:
        rows = await builder(keys)
    except Exception as exc:  # memory is best-effort; the issue must still ship
        logger.warning("build_reported_memory failed (%s); repetition memory is empty", type(exc).__name__)
        return []
    return _relevant_memory([row for row in rows or [] if isinstance(row, dict)], keys[: len(suffixes)], by_topic)


def _relevant_memory(
    memory: list[dict[str, Any]], latest_keys: list[str], by_topic: dict[str, list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """Keep yesterday's stories, then the last report of each older storyline a candidate may continue."""
    entries = [row for rows in by_topic.values() for row in rows]
    names = entity_tokens(entity for row in entries for entity in row.get("entities") or [])
    latest = [row for row in memory if str(row.get("ref") or "").partition(":")[0] in latest_keys]
    known = {str(row.get("storyline_key") or "").lower() for row in latest} - {""}
    older: list[tuple[int, dict[str, Any]]] = []
    for row in memory:  # newest issue first
        key = str(row.get("storyline_key") or "").lower()
        shared = len(entity_tokens(row.get("entities")) & names)
        if row in latest or not shared or key in known:
            continue
        known.update({key} - {""})
        older.append((shared, row))
    older.sort(key=lambda pair: -pair[0])
    return [*latest, *(row for _, row in older[: max(0, MAX_MEMORY_ROWS - len(latest))])]


def continue_storyline(item: Any, memory: list[dict[str, Any]], entries_by_id: dict[int, dict[str, Any]]) -> Any:
    """Give a story the storyline key of the earlier report it continues."""
    ref = str(_field(item, "follow_up_of", "") or "")
    prior = next((row for row in memory if ref and row.get("ref") == ref), None)
    if prior is None:
        signature = _item_signature(item, entries_by_id)
        prior = next((row for row in memory if is_same_event(signature, _memory_signature(row))), None)
    key = str((prior or {}).get("storyline_key") or "")
    return _with_fields(item, storyline_key=key) if key else item


async def previous_pm_cutoff_ms(
    memory: list[dict[str, Any]], digest_repo: Any, target_date: str,
) -> int | None:
    """Yesterday pm cutoff: memory rows' created_at_ms, else the previous pm digest created_at_ms."""
    stamps = [int(row["created_at_ms"]) for row in (memory or [])
              if isinstance(row, dict) and row.get("created_at_ms") is not None]
    if stamps and max(stamps) > 0:
        return max(stamps)
    getter = getattr(digest_repo, "get_digest", None) if digest_repo is not None else None
    if callable(getter):
        row = await getter(previous_issue_key(target_date, "pm"))
        if isinstance(row, dict) and row.get("created_at_ms") is not None:
            return int(row["created_at_ms"])
    return None


def _all_published_before(item: Any, entries_by_id: dict[int, dict[str, Any]], cutoff_ms: int | None) -> bool:
    if cutoff_ms is None:
        return False
    ids = list(_field(item, "entry_ids", []) or [])
    if not ids:
        return False
    stamps: list[int] = []
    for raw in ids:
        try:
            row = entries_by_id.get(int(raw))
        except (TypeError, ValueError):
            return False
        if not isinstance(row, dict) or row.get("published_at_ms") is None:
            return False
        try:
            stamps.append(int(row["published_at_ms"]))
        except (TypeError, ValueError):
            return False
    return bool(stamps) and all(stamp < int(cutoff_ms) for stamp in stamps)


def filter_repeats(
    items: list[Any],
    memory: list[dict[str, Any]] | None,
    entries_by_id: dict[int, dict[str, Any]] | None,
    *,
    cutoff_ms: int | None = None,
    exclude_ids: Any = (),
    run_key: str = "",
) -> tuple[list[Any], set[int], list[str]]:
    """Drop stale items repeating yesterday's pm memory; return (kept, merged_exclude_ids, dropped)."""
    entries = dict(entries_by_id or {})
    excluded = {int(i) for i in (exclude_ids or ())}
    memory_sigs = [_memory_signature(row) for row in (memory or []) if isinstance(row, dict)]
    if not memory_sigs:
        return list(items or []), excluded, []
    kept: list[Any] = []
    dropped: list[str] = []
    for item in items or []:
        sig = _item_signature(item, entries)
        matches = any(is_same_event(sig, mem_sig) for mem_sig in memory_sigs)
        if matches and _all_published_before(item, entries, cutoff_ms):
            ids = {int(i) for i in (_field(item, "entry_ids", []) or [])}
            excluded.update(ids)
            headline = str(_field(item, "headline_hint", "") or "")
            dropped.append(headline)
            logger.info("repetition drop run_key=%s reason=%s headline=%s", run_key, "stale", headline)
            continue
        kept.append(item)
    return kept, excluded, dropped


def validate_follow_ups(
    items: list[Any], memory: list[dict[str, Any]] | None, *, run_key: str = "",
) -> list[Any]:
    """Clear unknown memory refs and force ordinary follow-ups to tier=brief."""
    valid_refs = {str(row.get("ref") or "").strip() for row in (memory or [])
                  if isinstance(row, dict) and str(row.get("ref") or "").strip()}
    out: list[Any] = []
    for item in items or []:
        orig_ref = str(_field(item, "follow_up_of", "") or "").strip()
        orig_major = bool(_field(item, "major_turn", False))
        ref, major = orig_ref, orig_major
        headline = str(_field(item, "headline_hint", "") or "")
        if ref and ref not in valid_refs:
            logger.warning(
                "repetition invalid follow_up_of run_key=%s ref=%s headline=%s; treating as new",
                run_key, ref, headline,
            )
            ref, major = "", False
        elif not ref and major:
            logger.warning(
                "repetition major_turn_without_follow_up run_key=%s headline=%s; treating as new",
                run_key, headline,
            )
            major = False
        updates: dict[str, Any] = {}
        if ref:
            updates["follow_up_of"] = ref
            updates["major_turn"] = major
            if not major:
                updates["tier"] = "brief"
        else:
            if orig_ref:
                updates["follow_up_of"] = ""
            if orig_major:
                updates["major_turn"] = False
        if updates:
            item = _with_fields(item, **updates)
        out.append(item)
    return out


def _item_score(item: Any, entries_by_id: dict[int, dict[str, Any]]) -> int:
    scores: list[int] = []
    for row in _entry_rows(_field(item, "entry_ids", []) or [], entries_by_id):
        try:
            scores.append(int(row.get("importance_score") or 0))
        except (TypeError, ValueError):
            continue
    return max(scores, default=0)


def _rank_key(item: Any, entries_by_id: dict[int, dict[str, Any]]) -> tuple[int, int, int]:
    tier_rank = 0 if str(_field(item, "tier", "deep") or "deep").lower() != "brief" else 1
    score = _item_score(item, entries_by_id)
    topic = str(_field(item, "topic", "") or "")
    return tier_rank, -score, TOPIC_PRIORITY.get(topic, 99)


def dedupe_in_run(
    items: list[Any], entries_by_id: dict[int, dict[str, Any]] | None, *, run_key: str = "",
) -> tuple[list[Any], list[str]]:
    """Merge same-event stories across the whole issue; return (kept, merged_headlines)."""
    entries = dict(entries_by_id or {})
    records = [
        {"index": idx, "item": item, "sig": _item_signature(item, entries)}
        for idx, item in enumerate(items or [])
    ]
    order = sorted(range(len(records)), key=lambda i: _rank_key(records[i]["item"], entries))
    survivors: list[dict[str, Any]] = []
    merged: list[str] = []
    for pos in order:
        record = records[pos]
        match = next((r for r in survivors if is_same_event(r["sig"], record["sig"])), None)
        if match is None:
            survivors.append(record)
            continue
        kept_ids = [int(i) for i in (_field(match["item"], "entry_ids", []) or [])]
        drop_ids = [int(i) for i in (_field(record["item"], "entry_ids", []) or [])]
        merged_ids = list(dict.fromkeys([*kept_ids, *drop_ids]))[:10]
        match["item"] = _with_fields(match["item"], entry_ids=merged_ids)
        match["sig"] = _item_signature(match["item"], entries)
        headline = str(_field(record["item"], "headline_hint", "") or "")
        merged.append(headline)
        logger.info("repetition drop run_key=%s reason=%s headline=%s", run_key, "in_run_merged", headline)
    survivors.sort(key=lambda r: r["index"])
    return [r["item"] for r in survivors], merged
