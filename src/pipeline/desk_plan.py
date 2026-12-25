"""Compare the placed desk events with what earlier issues reported and write search queries (L4).

The model does not choose or order stories; code already did.
"""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, field_validator

from src.common.text_norm import wrap_untrusted
from src.engine.ranking import Placed
from src.pipeline.briefing_packing import _safe
from src.pipeline.briefing_prompts import _selection_memory_rows
from src.pipeline.evening_briefs import _LLM_FAILURES
from src.pipeline.evidence import _publisher
from src.pipeline.llm_client import LLMClient
from src.pipeline.prompts import _system_guard

logger = logging.getLogger(__name__)

_SCHEMA = (
    '{"events": [{"no": int, "skip": bool, "follow_up_of": str(<=60), "new_fact": str(<=60), "major_turn": bool, '
    '"storyline_key": str(<=60), "fact_query": str(<=200), "community_query": str(<=200), '
    '"expert_query": str(<=200), "outlet": str(<=40)}]}'
)
_INSTRUCTIONS = (
    "Compare today's news events with reported_memory, what earlier issues already reported (latest first). "
    "The events are already chosen and ordered: do not choose, rank, merge or drop any; return one object per "
    "event, with its no.\n"
    "follow_up_of: if the event continues a reported story with new facts, or repeats one, copy that exact "
    'ref from reported_memory (never invent a ref); otherwise "".\n'
    "new_fact: only with follow_up_of: what happened AFTER that report and is missing from its headline and "
    "facts_text, in a few Chinese words. Another outlet's coverage, more detail, background or a repeated "
    'statement of the same decision is not new: then write "".\n'
    "skip = true if the event was already reported and new_fact is empty.\n"
    "major_turn = true only for a major turning point of the story named in follow_up_of.\n"
    "storyline_key: when continuing, copy the old storyline_key verbatim; otherwise a short new key.\n"
    "Write 3 sharp search queries for every event: fact_query and expert_query are English or bilingual, "
    "each <= 12 words (fact_query = neutral factual cross-regional verification from wire agencies / "
    "US-UK-EU-China framing; expert_query = analyst/columnist deep-take keywords). community_query MUST be "
    "3-6 concise pure-English keywords (no Chinese characters, no full sentences) suitable for Reddit/HN "
    'search, e.g. "Fed rate cut Powell inflation"; the enricher adds the community domains itself. '
    "outlet = the usual name of the outlet behind the event's site, as a reader knows it (BBC, 中国新闻网). "
    "Output JSON only.\n\n"
)


@dataclass(frozen=True, slots=True)
class DeskDecision:
    """What earlier issues mean for one placed event, and how to search for it."""

    lead_id: int
    skip: bool
    follow_up_of: str
    major_turn: bool
    storyline_key: str
    fact_query: str
    community_query: str
    expert_query: str
    outlet: str = ""  # its usual name, for a brief that rests on one outlet


class _Answer(BaseModel):
    no: int
    skip: bool = False
    follow_up_of: str = ""
    new_fact: str = ""
    major_turn: bool = False
    storyline_key: str = ""
    fact_query: str = ""
    community_query: str = ""
    expert_query: str = ""
    outlet: str = ""

    @field_validator(
        "follow_up_of", "new_fact", "storyline_key", "fact_query", "community_query", "expert_query", "outlet",
        mode="before")
    @classmethod
    def _text(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator("skip", "major_turn", mode="before")
    @classmethod
    def _flag(cls, value: Any) -> Any:
        return False if value is None or value == "" else value


class _PlanOutput(BaseModel):
    events: list[_Answer]


def _event_row(number: int, item: Placed, entries_by_id: dict[int, dict[str, Any]]) -> dict[str, Any]:
    rows = [entries_by_id[i] for i in item.event.entry_ids if i in entries_by_id][:3]
    return {
        "no": number,
        "fact": _safe(item.event.fact, 100),
        "titles": [_safe(row.get("title_zh") or row.get("raw_title"), 200) for row in rows],
        "theme": _safe(item.event.theme, 20),
        "site": _publisher(rows[0].get("url")) if rows else "",
    }


def _decision(
    item: Placed, answer: _Answer, memory_keys: dict[str, str], reported_ms: dict[str, int],
) -> DeskDecision:
    """Apply the rules the model's answer must obey."""
    ref = answer.follow_up_of if answer.follow_up_of in memory_keys else ""
    # A story is only dropped when the model can name the report that already covered it: because no report
    # is newer than that issue, or because the model finds no new fact.
    reported = reported_ms.get(ref, 0)
    nothing_newer = reported > 0 and item.event.newest_ms <= reported
    news = bool(answer.new_fact) and not answer.skip
    major = bool(ref) and answer.major_turn
    fact = item.event.fact[:200]
    return DeskDecision(
        lead_id=item.event.entry_ids[0],
        skip=bool(ref) and (nothing_newer or not (major or news)),
        follow_up_of=ref, major_turn=major,
        storyline_key=(memory_keys.get(ref) or answer.storyline_key)[:60],
        fact_query=answer.fact_query[:200] or fact,
        community_query=answer.community_query[:200],  # English only, so the Chinese fact is no substitute
        expert_query=answer.expert_query[:200] or fact, outlet=_safe(answer.outlet, 40))


async def decide_follow_ups(
    llm_client: LLMClient, placed: Sequence[Placed], memory: list[dict[str, Any]] | None, *, stage: str,
    entries_by_id: dict[int, dict[str, Any]], now_ms: int,
) -> dict[int, DeskDecision] | None:
    """Return one decision per placed event, keyed by its representative id; None when the call fails."""
    if not placed:
        return {}
    nonce = secrets.token_hex(6)
    reported = _selection_memory_rows(memory)
    payload = {
        "events": [_event_row(number, item, entries_by_id) for number, item in enumerate(placed, start=1)],
        "reported_memory": reported,
    }
    wrapped, _ = wrap_untrusted(json.dumps(payload, ensure_ascii=False), nonce=nonce)
    try:
        output = await llm_client.complete_json(
            stage=stage, system_prompt=_system_guard(nonce, _SCHEMA, now_ms=now_ms),
            user_prompt=_INSTRUCTIONS + wrapped, schema_cls=_PlanOutput, max_tokens=20480)
    except _LLM_FAILURES as exc:
        logger.warning("Desk follow-up check failed (%s): %s", type(exc).__name__, exc)
        return None
    answers: dict[int, _Answer] = {}
    for answer in output.events:
        answers.setdefault(answer.no, answer)
    memory_keys = {row["ref"]: row["storyline_key"] for row in reported if row["ref"]}
    reported_ms = {str(row.get("ref")): int(row.get("created_at_ms") or 0) for row in memory or []}
    return {
        item.event.entry_ids[0]: _decision(item, answers.get(number) or _Answer(no=number), memory_keys, reported_ms)
        for number, item in enumerate(placed, start=1)
    }
