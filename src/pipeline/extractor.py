"""Stage 2 structured extraction with deterministic chunking and map-reduce fallback (L4)."""

from __future__ import annotations

from typing import Any

from src.common.schemas import (
    TOPIC_FALLBACK,
    VALID_TOPICS,
    EntityExtraction,
    IntelExtractionResult,
    MapChunkResult,
    NormalizedEntity,
    StanceType,
    TopicType,
)
from src.engine.rate_limiter import QuotaExceededError, RateLimitCooldownError
from src.pipeline.llm_client import LLMClient, SchemaValidationError, TransientLLMError
from src.pipeline.prompts import (
    build_extract_prompts,
    build_map_chunk_prompts,
    build_reduce_prompts,
)

SINGLE_SHOT_MAX_CHARS = 48_000
CHUNK_SIZE = 40_000
CHUNK_OVERLAP = 500
MAX_CHUNKS_PER_ITEM = 4


def _find_split_end(text: str, start: int, target_end: int) -> int:
    if target_end >= len(text):
        return len(text)
    floor = start + int((target_end - start) * 0.65)
    for sep in ("\n\n", "。", ". ", "\n", " "):
        idx = text.rfind(sep, floor, target_end)
        if idx != -1:
            return idx + len(sep)
    return target_end


def split_into_chunks(
    text: str,
    *,
    chunk_size: int = CHUNK_SIZE,
    overlap: int = CHUNK_OVERLAP,
    max_chunks: int = MAX_CHUNKS_PER_ITEM,
) -> tuple[list[str], bool]:
    """Split >24k text deterministically; sample head/mid/tail if >~65k chars."""
    cleaned = text.strip()
    if len(cleaned) <= SINGLE_SHOT_MAX_CHARS:
        return [cleaned], False

    contiguous_limit = chunk_size * max_chunks - overlap * max(0, max_chunks - 1)
    if len(cleaned) <= contiguous_limit:
        chunks: list[str] = []
        pos = 0
        while pos < len(cleaned) and len(chunks) < max_chunks - 1:
            end = _find_split_end(cleaned, pos, min(len(cleaned), pos + chunk_size))
            chunks.append(cleaned[pos:end].strip())
            if end >= len(cleaned):
                return chunks, False
            pos = max(pos + 1, end - overlap)
        remainder = cleaned[pos:].strip()
        if len(remainder) <= chunk_size:
            if remainder:
                chunks.append(remainder)
            return chunks, False

    if max_chunks == 1:
        return [cleaned[:chunk_size]], True
    span = max(0, len(cleaned) - chunk_size)
    sampled = [
        cleaned[int(span * i / (max_chunks - 1)) : int(span * i / (max_chunks - 1)) + chunk_size].strip()
        for i in range(max_chunks)
    ]
    return sampled, True


def _dedup_strings(values: list[str], limit: int) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        cleaned = v.strip()
        key = cleaned.lower()
        if cleaned and key not in seen:
            seen.add(key)
            out.append(cleaned)
            if len(out) >= limit:
                break
    return out


def deterministic_reduce_fallback(
    *,
    title: str,
    topic: TopicType,
    importance_score: int,
    map_results: list[MapChunkResult],
) -> IntelExtractionResult:
    """Zero-token merge fallback when Reduce fails or GENERAL quota pauses mid-item."""
    claims: list[str] = []
    catalysts: list[str] = []
    quotes: list[str] = []
    entities: list[EntityExtraction] = []
    seen_ent: set[tuple[str, str]] = set()
    stances: set[StanceType] = set()

    for chunk in map_results:
        claims.extend(chunk.key_claims)
        catalysts.extend(chunk.catalysts)
        quotes.extend(chunk.quotes)
        stances.add(chunk.stance)
        for ent in chunk.entities:
            key = (ent.entity_type, (ent.canonical_hint or ent.name).strip().lower())
            if key not in seen_ent:
                seen_ent.add(key)
                entities.append(ent)

    stance: StanceType = "INFO"
    non_neutral = {s for s in stances if s not in {"NEUTRAL", "INFO"}}
    if len(non_neutral) == 1:
        stance = next(iter(non_neutral))
    elif len(non_neutral) > 1:
        stance = "MIXED"
    elif "NEUTRAL" in stances:
        stance = "NEUTRAL"

    dedup_claims = _dedup_strings(claims, 10)
    summary = "；".join(dedup_claims[:4]) if dedup_claims else title[:200]
    return IntelExtractionResult(
        topic=topic,
        importance_score=max(1, min(10, importance_score)),
        stance=stance,
        title_zh=title[:200],
        summary_zh=summary[:2500],
        key_claims=dedup_claims,
        entities=entities[:20],
        catalysts=_dedup_strings(catalysts, 8),
        quotes=_dedup_strings(quotes, 5),
    )


def _coerce_topic(raw_topic: str | None) -> TopicType:
    if raw_topic in VALID_TOPICS:
        return raw_topic  # type: ignore[return-value]
    return TOPIC_FALLBACK  # type: ignore[return-value]


async def _extract_map_reduce(
    llm_client: LLMClient,
    *,
    title: str,
    topic: TopicType,
    score: int,
    published_ms: int,
    chunks: list[str],
    truncated: bool,
    anchor_score: int | None = None,
) -> IntelExtractionResult:
    map_results: list[MapChunkResult] = []
    for idx, chunk_text in enumerate(chunks):
        try:
            m_sys, m_usr = build_map_chunk_prompts(
                title=title, chunk_index=idx, total_chunks=len(chunks), chunk_text=chunk_text
            )
            m_res = await llm_client.complete_json(
                stage="extract_map",
                system_prompt=m_sys,
                user_prompt=m_usr,
                schema_cls=MapChunkResult,
                max_tokens=5120,
            )
            map_results.append(m_res)
        except (RateLimitCooldownError, TransientLLMError):
            raise
        except (QuotaExceededError, SchemaValidationError):
            if not map_results:
                raise
            break

    try:
        r_sys, r_usr = build_reduce_prompts(
            title=title,
            topic_hint=topic,
            published_at_ms=published_ms,
            truncated=truncated,
            map_results=map_results,
            triage_score=anchor_score,
        )
        return await llm_client.complete_json(
            stage="extract_reduce",
            system_prompt=r_sys,
            user_prompt=r_usr,
            schema_cls=IntelExtractionResult,
            max_tokens=15360,
        )
    except (QuotaExceededError, SchemaValidationError):
        return deterministic_reduce_fallback(
            title=title, topic=topic, importance_score=score, map_results=map_results
        )


async def run_extraction(
    llm_client: LLMClient,
    entity_normalizer: Any,
    raw_row: dict[str, Any],
    *,
    triage_score: int | None = None,
    triage_topic: str | None = None,
) -> tuple[IntelExtractionResult, list[NormalizedEntity], bool]:
    """Run Stage 2 single-shot or bounded map-reduce extraction and normalize entities."""
    title = str(raw_row.get("title") or "Untitled")
    author = raw_row.get("author")
    topic = _coerce_topic(triage_topic or raw_row.get("triage_topic") or raw_row.get("topic_hint"))
    raw_triage_score = triage_score if triage_score is not None else raw_row.get("triage_score")
    anchor_score: int | None = int(raw_triage_score) if raw_triage_score is not None else None
    score = int(triage_score or raw_row.get("triage_score") or 6)
    published_ms = int(raw_row["published_at_ms"])
    estimated = bool(raw_row.get("published_at_estimated", False))
    chunks, truncated = split_into_chunks(str(raw_row.get("raw_text") or ""))

    if len(chunks) == 1 and not truncated:
        sys_p, usr_p = build_extract_prompts(
            title=title, author=author, topic_hint=topic,
            published_at_ms=published_ms, published_at_estimated=estimated, text=chunks[0],
            triage_score=anchor_score,
        )
        extraction = await llm_client.complete_json(
            stage="extract", system_prompt=sys_p, user_prompt=usr_p,
            schema_cls=IntelExtractionResult, max_tokens=15360,
        )
    else:
        extraction = await _extract_map_reduce(
            llm_client, title=title, topic=topic, score=score,
            published_ms=published_ms, chunks=chunks, truncated=truncated,
            anchor_score=anchor_score,
        )
    if anchor_score is not None and extraction.importance_score > min(10, anchor_score + 1):
        extraction = extraction.model_copy(update={"importance_score": min(10, anchor_score + 1)})
    normalized = entity_normalizer.normalize(extraction.entities, topic=extraction.topic)
    return extraction, normalized, truncated
