"""Stage 1 pure-text triage module (L4)."""

from __future__ import annotations

from typing import Any

from src.common.schemas import TOPIC_FALLBACK, TriageResult
from src.common.text_norm import sample_triage_text
from src.pipeline.llm_client import LLMClient
from src.pipeline.prompts import build_triage_prompts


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
