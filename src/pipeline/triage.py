"""Stage 1 pure-text triage module (L4)."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError

from src.common.schemas import TriageBatchResult, TriageResult
from src.common.topics import TOPIC_FALLBACK
from src.common.text_norm import sample_triage_text
from src.pipeline.llm_client import LLMClient, SchemaValidationError
from src.pipeline.prompts import build_triage_batch_prompts, build_triage_prompts

logger = logging.getLogger(__name__)


async def run_triage(
    llm_client: LLMClient,
    raw_row: dict[str, Any],
    *,
    default_topic: str = TOPIC_FALLBACK,
) -> TriageResult:
    """Run Stage 1 triage using deterministic 4,000-char head+mid sampling."""
    raw_text = str(raw_row.get("raw_text") or "")
    sampled = sample_triage_text(raw_text, max_chars=4000)
    topic_hint = str(raw_row.get("topic_hint") or default_topic)
    raw_pub = raw_row.get("published_at_ms")
    pub_ms = int(raw_pub) if raw_pub is not None else None
    sys_prompt, usr_prompt = build_triage_prompts(
        title=str(raw_row.get("title") or "Untitled"),
        author=raw_row.get("author"),
        topic_hint=topic_hint,
        sampled_text=sampled,
        published_at_ms=pub_ms,
        published_at_estimated=bool(raw_row.get("published_at_estimated", False)),
    )
    return await llm_client.complete_json(
        stage="triage",
        system_prompt=sys_prompt,
        user_prompt=usr_prompt,
        schema_cls=TriageResult,
        max_tokens=2560,
    )


async def run_triage_batch(
    llm_client: LLMClient, raw_rows: Sequence[dict[str, Any]], *, default_topic: str = TOPIC_FALLBACK
) -> dict[int, TriageResult]:
    """Score several items in one request.

    Items the model skipped, repeated or answered badly are missing from the result, so that the
    caller can score them one by one.
    """
    system, user = build_triage_batch_prompts(raw_rows, default_topic=default_topic)
    try:
        answer = await llm_client.complete_json(
            stage="triage", system_prompt=system, user_prompt=user, schema_cls=TriageBatchResult,
            max_tokens=1024 + 512 * len(raw_rows))
    except SchemaValidationError as exc:
        logger.warning("Batch scoring failed; scoring %d item(s) one by one: %s", len(raw_rows), exc)
        return {}
    scored: dict[int, TriageResult] = {}
    repeated: set[int] = set()
    for raw in answer.items:
        number = raw.get("item") if isinstance(raw, dict) else None
        if not isinstance(number, int) or not 1 <= number <= len(raw_rows):
            continue
        raw_id = int(raw_rows[number - 1]["id"])
        if raw_id in scored:
            repeated.add(raw_id)
        try:
            scored[raw_id] = TriageResult.model_validate(raw)
        except ValidationError as exc:
            logger.warning("Batch score of raw_id=%s is invalid: %s", raw_id, exc.error_count())
    return {raw_id: result for raw_id, result in scored.items() if raw_id not in repeated}
