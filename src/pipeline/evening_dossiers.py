"""Deep stories of the evening digest: one checked dossier each (L4)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from src.common.schemas import EveningStoryDossier, EveningStoryPlanItem
from src.pipeline.briefing_prompts import build_story_dossier_prompts
from src.pipeline.drafts import IssueDraft
from src.pipeline.evening_briefs import _LLM_FAILURES, _safe_progress
from src.pipeline.llm_client import LLMClient

logger = logging.getLogger(__name__)


def _degraded_fields(item: EveningStoryPlanItem, local_entries: list[dict[str, Any]]) -> dict[str, Any]:
    summaries = [str(row.get("summary_zh") or row.get("raw_text") or "").strip() for row in local_entries]
    facts = " ".join(part for part in summaries if part)[:1200]
    return {"headline": item.headline_hint, "verified_facts": facts or "暂无足够可核实的细节，详见原文链接。",
            "perspectives": "", "community_and_experts": "", "storyline_key": item.storyline_key, "degraded": True}


async def _prior_story_context(
    item: EveningStoryPlanItem, *, story_repo: Any | None, memory: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Prior story facts (<=600 chars) for a major_turn follow-up, via story_repo or memory."""
    ref = str(item.follow_up_of or "").strip()
    if not ref or not item.major_turn:
        return None
    found = next((row for row in memory if str(row.get("ref") or "") == ref), None)
    prior: dict[str, Any] = dict(found) if found else {"ref": ref}
    getter = getattr(story_repo, "get_story_by_ref", None) if story_repo is not None else None
    if callable(getter):
        try:
            story = await getter(ref)
        except Exception as exc:  # read fallback to memory keeps the dossier alive
            logger.warning("get_story_by_ref failed for %s: %s", ref, type(exc).__name__)
            story = None
        if isinstance(story, dict):
            prior["headline"] = story.get("headline") or prior.get("headline") or ""
            if str(story.get("facts_text") or "").strip():
                prior["facts_text"] = story.get("facts_text")
    prior["facts_text"] = str(prior.get("facts_text") or "")[:600]
    return prior


async def _story_dossier(
    *, llm_client: LLMClient, target_date: str, item: EveningStoryPlanItem, local_entries: list[dict[str, Any]],
    enriched: dict[str, list[dict[str, Any]]], morning_context: dict[str, Any] | None, ref_ms: int,
    prior_story: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one dossier, degrading only this story on any LLM failure."""
    try:
        sys_p, usr_p = build_story_dossier_prompts(
            uk_date=target_date, plan_item=item, local_entries=local_entries,
            enriched=enriched, morning_context=morning_context, prior_story=prior_story, now_ms=ref_ms,
        )
        dossier = await llm_client.complete_json(
            stage="digest_dossier", system_prompt=sys_p, user_prompt=usr_p,
            schema_cls=EveningStoryDossier, max_tokens=10240,
        )
    except _LLM_FAILURES as exc:
        logger.warning("Dossier fallback for '%s' (%s): %s", item.headline_hint[:40], type(exc).__name__, exc)
        return _degraded_fields(item, local_entries)
    return {"headline": dossier.headline, "verified_facts": dossier.verified_facts,
            "perspectives": dossier.perspectives, "community_and_experts": dossier.community_and_experts,
            "storyline_key": item.storyline_key or dossier.storyline_key,
            "visual_blocks": dossier.visual_blocks.model_dump() if dossier.visual_blocks else None}


def _morning_context(item: EveningStoryPlanItem, morning_stories: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not item.upgraded_from_morning:
        return None
    ids = set(item.entry_ids)
    return next((row for row in morning_stories
                 if (item.storyline_key and row.get("storyline_key") == item.storyline_key)
                 or ids & set(row.get("entry_ids") or [])), None)


async def _run_dossiers(
    *, llm_client: LLMClient, target_date: str, items: list[EveningStoryPlanItem],
    entries_by_id: dict[int, dict[str, Any]], enriched_by_index: dict[int, dict[str, list[dict[str, Any]]]],
    morning_stories: list[dict[str, Any]], concurrency: int,
    on_progress: Callable[[], None] | None, ref_ms: int,
    story_repo: Any | None = None, yesterday_memory: list[dict[str, Any]] | None = None, draft: IssueDraft,
) -> list[dict[str, Any]]:
    semaphore = asyncio.Semaphore(max(1, int(concurrency)))
    results: list[dict[str, Any] | None] = [None] * len(items)

    async def run_one(index: int, item: EveningStoryPlanItem) -> None:
        async with semaphore:
            results[index] = draft.part(f"deep:{index}")
            if results[index] is not None:
                return
            prior = await _prior_story_context(
                item, story_repo=story_repo, memory=yesterday_memory or [])
            fields = results[index] = await _story_dossier(
                llm_client=llm_client, target_date=target_date, item=item,
                local_entries=[entries_by_id[i] for i in item.entry_ids if i in entries_by_id],
                enriched=enriched_by_index.get(index) or {},
                morning_context=_morning_context(item, morning_stories), ref_ms=ref_ms,
                prior_story=prior,
            )
            if not fields.get("degraded"):
                await draft.save(f"deep:{index}", fields)
            _safe_progress(on_progress)

    async with asyncio.TaskGroup() as group:
        for idx, plan_item in enumerate(items):
            group.create_task(run_one(idx, plan_item))
    return [fields for fields in results if fields is not None]
