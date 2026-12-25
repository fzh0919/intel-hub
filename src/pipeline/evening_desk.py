"""Evening selection through the editor desk: events in, story plan items out (L4).

Code decides what is printed and in which tier; the old topic quotas are not used here.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from src.common.schemas import EveningStoryPlanItem
from src.common.story_match import is_same_event
from src.config import RankingConfig
from src.engine.event_pool import with_related
from src.engine.ranking import Placed, effective_weights, evening_pick, rank
from src.pipeline.candidate_pool import _load_candidate_pool
from src.pipeline.desk_flow import FETCH_PER_TOPIC, desk_stats, run_desk_flow
from src.pipeline.desk_plan import DeskDecision
from src.pipeline.evidence import independent_publishers
from src.pipeline.llm_client import LLMClient
from src.pipeline.story_repetition import continue_storyline, filter_repeats

Rows = dict[int, dict[str, Any]]


@dataclass(frozen=True, slots=True)
class DeskSelection:
    """What the desk chose. ``notes`` is keyed by the lead id of a story and can be saved as JSON."""

    items: list[EveningStoryPlanItem]
    notes: dict[str, dict[str, Any]]  # {"desk": stats, "members": every report of the story}
    skipped: int  # already reported
    merged: int


async def load_desk_pool(
    intel_repo: Any, *, digest_min_score: int, exclude_source_ids: tuple[str, ...],
    candidate_max_age_hours: int, exclude_ids: Collection[int],
) -> dict[str, list[dict[str, Any]]]:
    """Fetch every candidate, without a per-source cap; the desk trims them itself."""
    by_topic = await _load_candidate_pool(
        intel_repo, digest_min_score=digest_min_score, pool_per_topic=FETCH_PER_TOPIC,
        exclude_source_ids=exclude_source_ids, source_soft_cap=None,
        candidate_max_age_hours=candidate_max_age_hours)
    excluded = {int(i) for i in exclude_ids}
    return {topic: [row for row in rows if int(row["id"]) not in excluded] for topic, rows in by_topic.items()}


def _morning_memory(stories: list[dict[str, Any]], run_key: str, entries: Rows) -> list[dict[str, Any]]:
    """Give this morning's stories the refs and entity names that reported memory has."""
    rows = []
    for story in stories:
        names = [
            str(entity.get("display_name") or entity.get("canonical_id") or "") if isinstance(entity, dict)
            else str(entity)
            for i in story.get("entry_ids") or [] for entity in (entries.get(int(i)) or {}).get("entities") or []]
        rows.append({**story, "ref": f"{run_key}:{story.get('story_code') or ''}", "entities": list(dict.fromkeys(names))})
    return rows


def _local_decision(placed: Placed, key: str) -> DeskDecision:
    fact = placed.event.fact[:200]
    return DeskDecision(
        lead_id=placed.event.lead_id, skip=False, follow_up_of="", major_turn=False, storyline_key=key,
        fact_query=fact, community_query="", expert_query=fact)


def _local_check(
    placed: list[Placed], morning: list[dict[str, Any]], memory: list[dict[str, Any]], entries: Rows, *,
    cutoff_ms: int | None, run_key: str,
) -> tuple[list[Placed], dict[int, DeskDecision], dict[int, dict[str, Any]]]:
    """Compare with earlier issues without the model, when the follow-up check failed."""
    morning_ms = max((int(row.get("created_at_ms") or 0) for row in morning), default=0)
    kept: list[Placed] = []
    decisions: dict[int, DeskDecision] = {}
    upgraded: dict[int, dict[str, Any]] = {}
    for item in placed:
        lead, ids = item.event.lead_id, list(item.event.entry_ids)
        probe = {"entry_ids": ids, "headline_hint": item.event.fact, "storyline_key": ""}
        probe["entities"] = [e for i in ids for e in (entries.get(i) or {}).get("entities") or []]
        am = next((
            row for row in morning
            if set(ids) & set(row.get("entry_ids") or [])
            or is_same_event({**probe, "headline": item.event.fact}, row)), None)
        # filter_repeats sees every member, so its age test uses the newest report of the event.
        stale = not filter_repeats([probe], memory, entries, cutoff_ms=cutoff_ms, run_key=run_key)[0]
        if stale or (am is not None and item.event.newest_ms < morning_ms):
            continue
        if am is not None:
            upgraded[lead] = am
        key = str(continue_storyline(probe, memory, entries).get("storyline_key") or "")
        kept.append(item)
        decisions[lead] = _local_decision(item, key)
    return kept, decisions, upgraded


def _headline_hint(placed: Placed, tier: str, entries: Rows, outlet: str) -> str:
    """Briefs resting on one outlet name it, as the old planner was told to."""
    fact = placed.event.fact
    if tier != "brief" or placed.event.publishers > 1:
        return fact[:160]
    if not outlet:
        rows = [entries[i] for i in placed.event.entry_ids if i in entries]
        outlet = next(iter(independent_publishers(rows)), "") or str(rows[0].get("source_id") or "" if rows else "")
    return (f"据 {outlet} 报道，{fact}" if outlet else fact)[:160]


def _plan_item(
    placed: Placed, decision: DeskDecision, morning: dict[str, Any] | None, tier: str, entries: Rows,
) -> EveningStoryPlanItem:
    """A morning story with new facts is an upgrade, not a follow-up."""
    deep = tier == "deep"
    key = str((morning or {}).get("storyline_key") or decision.storyline_key)
    return EveningStoryPlanItem(
        topic=placed.event.topic, tier="deep" if deep else "brief",
        headline_hint=_headline_hint(placed, tier, entries, decision.outlet), entry_ids=[placed.event.lead_id], storyline_key=key[:80],
        upgraded_from_morning=morning is not None,
        follow_up_of="" if morning else decision.follow_up_of, major_turn=not morning and decision.major_turn,
        fact_query=decision.fact_query if deep else "", community_query=decision.community_query if deep else "",
        expert_query=decision.expert_query if deep else "")


def _mark_spotlight(items: list[EveningStoryPlanItem], entries: Rows) -> list[EveningStoryPlanItem]:
    for index, item in enumerate(items):
        if item.tier == "deep" and item.topic == "tech_ai" and any(
                (entries.get(i) or {}).get("source_type") == "github_rising" for i in item.entry_ids):
            items[index] = item.model_copy(update={"is_github_spotlight": True})
            break
    return items


def _expand(
    items: list[EveningStoryPlanItem], by_lead: dict[int, Placed], entries: Rows,
) -> tuple[list[EveningStoryPlanItem], dict[str, dict[str, Any]]]:
    """Turn the lead ids of each story into its reports to write from, and note all of its members."""
    out: list[EveningStoryPlanItem] = []
    notes: dict[str, dict[str, Any]] = {}
    for item in items:
        ids = [i for lead in item.entry_ids for i in by_lead[lead].event.entry_ids]
        related = [other for i in ids for other in (entries.get(i) or {}).get("related_ids") or []]
        lead = item.entry_ids[0]
        notes[str(lead)] = {"desk": desk_stats(by_lead[lead]), "members": list(dict.fromkeys([*ids, *related]))}
        out.append(item.model_copy(update={"entry_ids": with_related(ids, entries)}))
    return out, notes


async def select_with_desk(
    llm_client: LLMClient, ranking: RankingConfig, by_topic: dict[str, list[dict[str, Any]]], *,
    morning_stories: list[dict[str, Any]], memory: list[dict[str, Any]], cutoff_ms: int | None,
    target_date: str, ref_ms: int,
) -> DeskSelection | None:
    """Choose tonight's stories. None means the caller must use the old selection path."""
    run_key = f"{target_date}-pm"
    entries = {int(row["id"]): row for rows in by_topic.values() for row in rows}
    morning = _morning_memory(morning_stories, f"{target_date}-am", entries)
    result = await run_desk_flow(
        llm_client, by_topic, [*morning, *memory], ranking=ranking, stage="digest_select", now_ms=ref_ms)
    if result is None:
        return None
    if result.checked:
        placed, decisions = result.placed, result.decisions
        refs = {row["ref"]: row for row in morning}
        upgraded = {lead: refs[d.follow_up_of] for lead, d in decisions.items() if d.follow_up_of in refs}
        skipped = sum(d.skip for d in decisions.values())
    else:
        kept, decisions, upgraded = _local_check(
            result.placed, morning, memory, entries, cutoff_ms=cutoff_ms, run_key=run_key)
        skipped = len(result.placed) - len(kept)
        placed = rank([item.event for item in kept], effective_weights(ranking), now_ms=ref_ms)
    force_brief = {
        lead for lead, made in decisions.items() if made.follow_up_of and not made.major_turn and lead not in upgraded}
    deep, briefs = evening_pick(placed, force_brief=force_brief)
    items = [
        _plan_item(item, decisions[item.event.lead_id], upgraded.get(item.event.lead_id), tier, entries)
        for tier, picked in (("deep", deep), ("brief", briefs)) for item in picked]
    # No second merge here: the desk kept these apart, also when two continue one earlier story.
    items, notes = _expand(items, {item.event.lead_id: item for item in placed}, entries)
    merged = sum(len(item.event.entry_ids) - 1 for item in [*deep, *briefs])
    return DeskSelection(_mark_spotlight(items, entries), notes, skipped, merged)
