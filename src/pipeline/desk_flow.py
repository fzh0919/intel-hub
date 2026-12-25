"""The editor desk from candidates to ordered events, shared by both briefings (L4)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.config import RankingConfig
from src.engine.ranking import Placed, effective_weights, rank, trim_candidates
from src.pipeline.desk_plan import DeskDecision, decide_follow_ups
from src.pipeline.editor_desk import run_desk
from src.pipeline.llm_client import LLMClient

FETCH_PER_TOPIC = 600  # the desk trims by age and score itself
_SHORTLIST = 35


@dataclass(frozen=True, slots=True)
class DeskResult:
    """Events in final order, without those an earlier issue already covered."""

    placed: list[Placed]
    decisions: dict[int, DeskDecision]  # by lead id; empty when the follow-up check failed
    checked: bool  # False: the caller must compare with earlier issues itself

    def brief_only(self) -> set[int]:
        """Lead ids of ordinary follow-ups, which are never deep stories."""
        return {lead for lead, made in self.decisions.items() if made.follow_up_of and not made.major_turn}


async def run_desk_flow(
    llm_client: LLMClient, by_topic: dict[str, list[dict[str, Any]]], memory: list[dict[str, Any]], *,
    ranking: RankingConfig, stage: str, now_ms: int,
) -> DeskResult | None:
    """Merge, rate, compare with earlier issues and order. None means: use the old selection path."""
    rows = trim_candidates([row for rows in by_topic.values() for row in rows], now_ms=now_ms)
    events = await run_desk(llm_client, rows, ranking=ranking, now_ms=now_ms)
    if events is None:
        return None
    weights = effective_weights(ranking)
    shortlist = rank(events, weights, now_ms=now_ms)[:_SHORTLIST]
    decisions = await decide_follow_ups(
        llm_client, shortlist, memory, stage=stage, entries_by_id={int(row["id"]): row for row in rows}, now_ms=now_ms)
    if decisions is None:
        return DeskResult(shortlist, {}, checked=False)
    # Rank again, so that only stories that will be printed count towards a theme.
    kept = [item.event for item in shortlist if not decisions[item.event.lead_id].skip]
    return DeskResult(rank(kept, weights, now_ms=now_ms), decisions, checked=True)


def desk_stats(item: Placed) -> dict[str, Any]:
    """What a story keeps about its place, for /story and for tuning the weights."""
    event = item.event
    return {
        "score": round(item.score, 1), "factor": round(item.factor, 2), "hot": item.hot, "theme": event.theme,
        "world": event.world, "reader": event.reader, "interest": event.interest, "novelty": event.novelty,
        "basis": event.basis, "publishers": event.publishers}
