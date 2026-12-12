"""Evening deep/brief allocation (normalize_plan) and shared digest helpers (L4)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from src.common.schemas import ACTIVE_TOPICS, BriefStorySummary, EveningStoryPlanItem
from src.engine.rate_limiter import QuotaExceededError, RateLimitCooldownError
from src.pipeline.briefing_packing import build_brief_story_prompts
from src.pipeline.html_blocks import safe_http_url
from src.pipeline.llm_client import SchemaValidationError, TransientLLMError

logger = logging.getLogger(__name__)
_LLM_FAILURES = (QuotaExceededError, RateLimitCooldownError, TransientLLMError, SchemaValidationError)


def _truncate_sentence(text: str, limit: int = 420) -> str:
    """Collapse whitespace and cut at the last sentence boundary before limit."""
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    window = collapsed[:limit]
    best = -1
    for mark in ("。", "！", "？", ". ", "! ", "? "):
        idx = window.rfind(mark)
        if idx >= limit // 2:
            best = max(best, idx + len(mark))
    if best > 0:
        return collapsed[:best].strip()
    return collapsed[: limit - 1].rstrip() + "…"


def _safe_progress(on_progress: Callable[[], None] | None) -> None:
    if on_progress is None:
        return
    try:
        on_progress()
    except Exception as exc:  # heartbeat callbacks must never abort synthesis
        logger.warning("Digest progress callback failed: %s", type(exc).__name__)


def _deterministic_item(topic: str, row: dict[str, Any]) -> EveningStoryPlanItem:
    title = str(row.get("title_zh") or row.get("raw_title") or "Untitled")[:150]
    return EveningStoryPlanItem(
        topic=topic, headline_hint=title, entry_ids=[int(row["id"])],
        storyline_key=str(row.get("storyline_key") or "")[:80],
        fact_query=title[:200], community_query=title[:200], expert_query=title[:200])


def _item_score(item: EveningStoryPlanItem, entries_by_id: dict[int, dict[str, Any]]) -> int:
    scores = [int((entries_by_id.get(i) or {}).get("importance_score") or 0) for i in item.entry_ids]
    return max(scores, default=0)


def _allowed_ids(
    by_topic: dict[str, list[dict[str, Any]]], entries_by_id: dict[int, dict[str, Any]]
) -> dict[str, set[int]]:
    allowed: dict[str, set[int]] = {topic: set() for topic in ACTIVE_TOPICS}
    for topic, rows in (by_topic or {}).items():
        if topic in allowed:
            allowed[topic].update(int(row["id"]) for row in rows or [])
    for entry_id, row in (entries_by_id or {}).items():
        topic = str(row.get("topic") or "")
        if topic in allowed:
            allowed[topic].add(int(entry_id))
    return allowed


def _clean_queues(
    items: list[EveningStoryPlanItem], allowed: dict[str, set[int]]
) -> tuple[dict[str, list[EveningStoryPlanItem]], dict[str, list[EveningStoryPlanItem]]]:
    deep_q: dict[str, list[EveningStoryPlanItem]] = {topic: [] for topic in ACTIVE_TOPICS}
    brief_q: dict[str, list[EveningStoryPlanItem]] = {topic: [] for topic in ACTIVE_TOPICS}
    for item in items or []:
        topic = str(getattr(item, "topic", "") or "")
        if topic not in allowed:
            continue
        ids = [i for i in dict.fromkeys(int(x) for x in (item.entry_ids or [])) if i in allowed[topic]]
        if not ids:
            continue
        cleaned = item.model_copy(update={"entry_ids": ids})
        tier = str(getattr(item, "tier", "deep") or "deep").lower()
        (brief_q if tier == "brief" else deep_q)[topic].append(cleaned)
    return deep_q, brief_q


def _unused_ids(item: EveningStoryPlanItem, used: set[int]) -> list[int]:
    return [i for i in dict.fromkeys(int(x) for x in item.entry_ids) if i not in used]


def _pop_valid(
    queue: list[EveningStoryPlanItem], used: set[int], *, tier: str | None = None
) -> EveningStoryPlanItem | None:
    """Pop the first queue item with unused ids, discarding fully-used items ahead of it."""
    index = 0
    while index < len(queue):
        ids = _unused_ids(queue[index], used)
        if not ids:
            queue.pop(index)
            continue
        item = queue.pop(index)
        used.update(ids)
        update: dict[str, Any] = {"entry_ids": ids}
        if tier is not None:
            update["tier"] = tier
        return item.model_copy(update=update)
    return None


def _query_fill(
    item: EveningStoryPlanItem, ids: list[int], entries_by_id: dict[int, dict[str, Any]]
) -> dict[str, str]:
    """Fill empty Tavily queries from headline (brief items ship with empty queries)."""
    base = str(item.headline_hint or "").strip()
    if not base:
        for entry_id in ids:
            row = entries_by_id.get(entry_id) or {}
            base = str(row.get("title_zh") or row.get("raw_title") or "").strip()
            if base:
                break
    fallback = base[:200]
    if not fallback:
        return {}
    return {
        field: fallback
        for field in ("fact_query", "community_query", "expert_query")
        if not str(getattr(item, field, "") or "").strip()
    }


def _pop_upgradeable(
    queue: list[EveningStoryPlanItem], used: set[int], exclude_ids: set[int],
    entries_by_id: dict[int, dict[str, Any]],
) -> EveningStoryPlanItem | None:
    """Pop first brief item not fully excluded; fully-excluded items stay for the brief phase."""
    index = 0
    while index < len(queue):
        ids = _unused_ids(queue[index], used)
        if not ids:
            queue.pop(index)
            continue
        if exclude_ids and set(ids) <= exclude_ids:
            index += 1
            continue
        item = queue.pop(index)
        used.update(ids)
        update: dict[str, Any] = {"entry_ids": ids, "tier": "deep", **_query_fill(item, ids, entries_by_id)}
        return item.model_copy(update=update)
    return None


def _next_score(
    queue: list[EveningStoryPlanItem], used: set[int], entries_by_id: dict[int, dict[str, Any]]
) -> int:
    for item in queue:
        if _unused_ids(item, used):
            return _item_score(item, entries_by_id)
    return -1


def _sorted_rows(by_topic: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    return {
        topic: sorted(rows or [], key=lambda r: (-int(r.get("importance_score") or 0),
                                                  -int(r.get("published_at_ms") or 0)))
        for topic, rows in (by_topic or {}).items() if topic in ACTIVE_TOPICS
    }


def _top_up_one(
    topic: str, deep_list: list[EveningStoryPlanItem],
    brief_q: dict[str, list[EveningStoryPlanItem]],
    sorted_rows: dict[str, list[dict[str, Any]]],
    used: set[int], exclude_ids: set[int],
    entries_by_id: dict[int, dict[str, Any]],
) -> bool:
    upgraded = _pop_upgradeable(brief_q[topic], used, exclude_ids, entries_by_id)
    if upgraded is not None:
        deep_list.append(upgraded)
        return True
    for row in sorted_rows.get(topic) or []:
        row_id = int(row["id"])
        if row_id in used or row_id in exclude_ids:
            continue
        used.add(row_id)
        deep_list.append(_deterministic_item(topic, row))
        return True
    return False


def _fill_deep_rounds(
    deep: dict[str, list[EveningStoryPlanItem]],
    deep_q: dict[str, list[EveningStoryPlanItem]],
    used: set[int], *, entries_by_id: dict[int, dict[str, Any]],
    deep_max_per_topic: int, deep_cap: int,
) -> None:
    """Cross-topic round-robin; topics ordered by next item's top score (ties: ACTIVE_TOPICS)."""
    while sum(len(rows) for rows in deep.values()) < deep_cap:
        topics = [
            topic for topic in ACTIVE_TOPICS
            if len(deep[topic]) < deep_max_per_topic and _next_score(deep_q[topic], used, entries_by_id) >= 0
        ]
        if not topics:
            return
        topics.sort(key=lambda t: (-_next_score(deep_q[t], used, entries_by_id), ACTIVE_TOPICS.index(t)))
        progressed = False
        for topic in topics:
            if sum(len(rows) for rows in deep.values()) >= deep_cap:
                break
            item = _pop_valid(deep_q[topic], used)
            if item is not None:
                deep[topic].append(item)
                progressed = True
        if not progressed:
            return


def _demote_remaining(
    deep_q: dict[str, list[EveningStoryPlanItem]],
    brief_q: dict[str, list[EveningStoryPlanItem]],
) -> None:
    for topic in ACTIVE_TOPICS:
        demoted = [item.model_copy(update={"tier": "brief"}) for item in deep_q[topic]]
        brief_q[topic] = [*demoted, *brief_q[topic]]
        deep_q[topic] = []


def _fill_briefs(
    brief: dict[str, list[EveningStoryPlanItem]],
    brief_q: dict[str, list[EveningStoryPlanItem]],
    used: set[int], *, deep_total: int, brief_max_per_topic: int, max_total: int,
) -> None:
    budget = max(0, max_total - deep_total)

    def _taken() -> int:
        return sum(len(rows) for rows in brief.values())

    while _taken() < budget:
        progressed = False
        for topic in ACTIVE_TOPICS:
            if _taken() >= budget:
                return
            if len(brief[topic]) >= brief_max_per_topic:
                continue
            item = _pop_valid(brief_q[topic], used, tier="brief")
            if item is not None:
                brief[topic].append(item)
                progressed = True
        if not progressed:
            return


def _norm_key(value: Any) -> str:
    return str(value or "").strip().lower()


def _field_of(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _with_tier(item: Any, tier: str) -> Any:
    if isinstance(item, dict):
        out = dict(item)
        out["tier"] = tier
        return out
    copy = getattr(item, "model_copy", None)
    return copy(update={"tier": tier}) if callable(copy) else item


def demote_stale(
    items: list[Any],
    yesterday: list[dict[str, Any]] | None,
    entries_by_id: dict[int, dict[str, Any]] | None,
    *,
    cutoff_ms: int | None = None,
) -> tuple[list[Any], set[int]]:
    """Demote deep items repeating a yesterday evening storyline with no newer extraction.

    An item is stale when its storyline_key (trimmed/lowercased) matches a yesterday
    story and the newest ``extracted_at_ms`` among its entries is <= cutoff. Cutoff is
    the explicit ``cutoff_ms`` when given, else the per-key max ``created_at_ms`` of the
    matching yesterday rows. Returns (items, demoted_entry_ids) so callers can feed the
    ids into ``normalize_plan(exclude_ids=...)`` and prevent top-up resurrecting them.
    """
    entries = entries_by_id or {}
    rows = [r for r in (yesterday or []) if isinstance(r, dict)]
    if not rows:
        return list(items or []), set()
    created_by_key: dict[str, int] = {}
    row_keys: set[str] = set()
    for row in rows:
        key = _norm_key(row.get("storyline_key"))
        if key:
            row_keys.add(key)
        created = row.get("created_at_ms")
        if key and created is not None:
            created_by_key[key] = max(created_by_key.get(key, 0), int(created))
    out: list[Any] = []
    demoted: set[int] = set()
    for item in items or []:
        if str(_field_of(item, "tier") or "deep").lower() != "deep":
            out.append(item)
            continue
        key = _norm_key(_field_of(item, "storyline_key"))
        if not key or key not in row_keys:
            out.append(item)
            continue
        # Explicit cutoff applies to every key hit; otherwise fall back to per-key created_at_ms.
        cutoff = int(cutoff_ms) if cutoff_ms is not None else created_by_key.get(key)
        if cutoff is None:
            out.append(item)
            continue
        entry_ids = [int(i) for i in (_field_of(item, "entry_ids") or [])]
        if not entry_ids:
            out.append(item)
            continue
        latest_extracted = max(
            int((entries.get(i) or {}).get("extracted_at_ms") or 0) for i in entry_ids)
        if latest_extracted <= cutoff:
            out.append(_with_tier(item, "brief"))
            demoted.update(entry_ids)
        else:
            out.append(item)
    return out, demoted


def normalize_plan(
    items: list[EveningStoryPlanItem],
    by_topic: dict[str, list[dict[str, Any]]],
    *,
    entries_by_id: dict[int, dict[str, Any]] | None = None,
    min_per_topic: int = 1,
    deep_max_per_topic: int = 3,
    brief_max_per_topic: int = 3,
    deep_max_total: int = 10,
    max_total: int = 20,
    exclude_ids: Any = (),
) -> list[EveningStoryPlanItem]:
    """Allocate deep/brief stories: guarantee -> top-up -> round-robin -> demote -> brief fill."""
    entries = dict(entries_by_id or {})
    excluded = {int(i) for i in (exclude_ids or ())}
    deep_cap = max(0, min(int(deep_max_total), int(max_total)))
    allowed = _allowed_ids(by_topic or {}, entries)
    deep_q, brief_q = _clean_queues(items, allowed)
    sorted_rows = _sorted_rows(by_topic or {})
    used: set[int] = set()
    deep: dict[str, list[EveningStoryPlanItem]] = {topic: [] for topic in ACTIVE_TOPICS}
    brief: dict[str, list[EveningStoryPlanItem]] = {topic: [] for topic in ACTIVE_TOPICS}

    for topic in ACTIVE_TOPICS:  # 1) guarantee round: first deep per topic
        if sum(len(r) for r in deep.values()) >= deep_cap or len(deep[topic]) >= deep_max_per_topic:
            continue
        first = _pop_valid(deep_q[topic], used)
        if first is not None:
            deep[topic].append(first)

    for topic in ACTIVE_TOPICS:  # 2) top up to min_per_topic per topic
        while (
            len(deep[topic]) < min_per_topic
            and len(deep[topic]) < deep_max_per_topic
            and sum(len(r) for r in deep.values()) < deep_cap
            and _top_up_one(topic, deep[topic], brief_q, sorted_rows, used, excluded, entries)
        ):
            pass

    _fill_deep_rounds(deep, deep_q, used, entries_by_id=entries,
                      deep_max_per_topic=deep_max_per_topic, deep_cap=deep_cap)  # 3)
    _demote_remaining(deep_q, brief_q)  # 4) overflow deep -> brief queue front (not dropped)
    deep_total = sum(len(r) for r in deep.values())
    _fill_briefs(brief, brief_q, used, deep_total=deep_total,
                 brief_max_per_topic=brief_max_per_topic, max_total=int(max_total))  # 5)
    return [item for topic in ACTIVE_TOPICS for item in (*deep[topic], *brief[topic])]


def story_links(
    local_entries: list[dict[str, Any]], enriched: dict[str, list[dict[str, Any]]], *, max_links: int = 4
) -> list[tuple[str, str]]:
    """Round-robin one link per bucket (原文/核实/讨论/观点), then second picks fill max_links."""
    buckets = (("原文", [row.get("url") for row in local_entries[:2]]),
               ("核实", [row.get("url") for row in (enriched.get("facts_web") or [])[:2]]),
               ("讨论", [row.get("url") for row in (enriched.get("community_web") or [])[:2]]),
               ("观点", [row.get("url") for row in (enriched.get("expert_web") or [])[:2]]))
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for slot in range(2):
        for prefix, urls in buckets:
            if len(out) >= max_links:
                return out
            valid = safe_http_url(urls[slot]) if slot < len(urls) else None
            if valid and valid not in seen:
                seen.add(valid)
                out.append((f"{prefix}{slot + 1}", valid))
    return out


_story_links = story_links


def _item_field(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    value = getattr(item, name, default)
    if value is not default:
        return value
    return default


def _is_rule_only(item: Any) -> bool:
    return bool(_item_field(item, "rule_only", False))


def _fallback_brief_text(local_entries: list[dict[str, Any]]) -> str:
    if not local_entries:
        return "详见原文条目。"
    top = max(local_entries, key=lambda r: int(r.get("importance_score") or 0))
    text = str(top.get("summary_zh") or top.get("raw_text") or "").strip()
    return _truncate_sentence(text, limit=600) or "详见原文条目。"


def _brief_story_dict(
    item: Any, local_entries: list[dict[str, Any]], headline: str, facts_text: str,
    *, brief_fallback: bool, rule_only: bool,
) -> dict[str, Any]:
    links = story_links(local_entries, {}, max_links=2)
    return {
        "topic": str(_item_field(item, "topic", "") or ""),
        "tier": "brief",
        "headline": str(headline or "")[:160],
        "facts_text": str(facts_text or "")[:2500],
        "perspectives_text": "",
        "community_text": "",
        "entry_ids": list(_item_field(item, "entry_ids", []) or []),
        "storyline_key": str(_item_field(item, "storyline_key", "") or "")[:80],
        "web_sources": [{"label": label, "url": url} for label, url in links],
        "links": links,
        "upgraded_from_morning": False,
        "is_github_spotlight": False,
        "visual_blocks": {},
        "enrichment_stats": {"brief_fallback": bool(brief_fallback), "rule_only": bool(rule_only)},
    }


async def brief_one(
    *, llm_client: Any, target_date: str, item: Any, local_entries: list[dict[str, Any]], ref_ms: int,
) -> dict[str, Any]:
    """Condense one brief story (<=5 sentences, zero web search); degrade on LLM failure only."""
    entries = list(local_entries or [])
    headline_hint = str(_item_field(item, "headline_hint", "") or "")
    if _is_rule_only(item):
        return _brief_story_dict(item, entries, headline_hint, _fallback_brief_text(entries),
                                 brief_fallback=True, rule_only=True)
    try:
        sys_p, usr_p = build_brief_story_prompts(
            uk_date=target_date, topic=str(_item_field(item, "topic", "") or ""),
            headline_hint=headline_hint, entries=entries, now_ms=ref_ms)
        result = await llm_client.complete_json(
            stage="digest_brief", system_prompt=sys_p, user_prompt=usr_p,
            schema_cls=BriefStorySummary, max_tokens=2048)
    except _LLM_FAILURES as exc:
        logger.warning("Brief fallback for '%s' (%s): %s", headline_hint[:40], type(exc).__name__, exc)
        return _brief_story_dict(item, entries, headline_hint, _fallback_brief_text(entries),
                                 brief_fallback=True, rule_only=False)
    return _brief_story_dict(item, entries, str(result.headline), str(result.brief),
                             brief_fallback=False, rule_only=False)


async def run_briefs(
    *, llm_client: Any, target_date: str, items: list[Any],
    entries_by_id: dict[int, dict[str, Any]] | None = None, concurrency: int = 3,
    on_progress: Callable[[], None] | None = None, ref_ms: int = 0,
    resolved_entries: dict[int, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Run brief condensation concurrently; rule-only items never touch the LLM."""
    source = entries_by_id if entries_by_id is not None else (resolved_entries or {})
    semaphore = asyncio.Semaphore(max(1, int(concurrency)))
    results: list[dict[str, Any] | None] = [None] * len(items)

    async def run_one(index: int, item: Any) -> None:
        async with semaphore:
            local = [source[i] for i in (_item_field(item, "entry_ids", []) or []) if i in source]
            results[index] = await brief_one(
                llm_client=llm_client, target_date=target_date, item=item,
                local_entries=local, ref_ms=ref_ms)
            _safe_progress(on_progress)

    async with asyncio.TaskGroup() as group:
        for idx, plan_item in enumerate(items):
            group.create_task(run_one(idx, plan_item))
    return [fields for fields in results if fields is not None]
