"""Stage 3 20:00 UK Evening Deep Digest: selection, 3-way enrichment, dossiers, Telegram (L4)."""

from __future__ import annotations

import asyncio
import html
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from src.common.schemas import ACTIVE_TOPICS, EveningSelectionPlan, EveningStoryDossier, EveningStoryPlanItem
from src.common.time_utils import ms_to_uk_date, now_utc_ms
from src.pipeline.briefing_html import (
    TOPIC_LABELS, build_funnel_stats, format_html_link, render_evening_issue,
    safe_http_url, split_telegram_html, strip_html_tags,
)
from src.pipeline.briefing_prompts import build_evening_selection_prompts, build_story_dossier_prompts
from src.pipeline.evening_briefs import (
    _LLM_FAILURES, _deterministic_item, _safe_progress, _story_links, demote_stale,
    normalize_plan, run_briefs,
)
from src.pipeline.llm_client import LLMClient
from src.pipeline.photo_curator import curate_evening_photos
from src.pipeline.story_enricher import enrich_evening_stories

logger = logging.getLogger(__name__)

def _esc(value: Any) -> str:
    return html.escape(str(value or "").strip(), quote=True)

def _by_active_topic(by_topic: dict[str, list[dict[str, Any]]] | None) -> dict[str, list[dict[str, Any]]]:
    data = by_topic or {}
    return {topic: list(data.get(topic) or []) for topic in ACTIVE_TOPICS}

def _cap_per_source(rows: list[dict[str, Any]], cap: int | None, limit: int) -> list[dict[str, Any]]:
    """Two-pass soft per-source cap: first pass respects cap, second backfills to limit."""
    pool = list(rows or [])
    if cap is None or int(cap) <= 0:
        return pool[:limit]
    counts: dict[str, int] = {}
    first: list[dict[str, Any]] = []
    rest: list[dict[str, Any]] = []
    for row in pool:
        sid = str(row.get("source_id") or "")
        if counts.get(sid, 0) < int(cap):
            counts[sid] = counts.get(sid, 0) + 1
            first.append(row)
        else:
            rest.append(row)
    return (first + rest)[:limit]

async def _load_candidate_pool(
    intel_repo: Any, *, digest_min_score: int, pool_per_topic: int,
    exclude_source_ids: tuple[str, ...], source_soft_cap: int | None,
) -> dict[str, list[dict[str, Any]]]:
    """Fetch the per-topic candidate pool, optionally soft-capping rows per source."""
    fetch_limit = pool_per_topic * 2 if source_soft_cap is not None else pool_per_topic
    by_topic = _by_active_topic(await intel_repo.fetch_unassigned_for_digest(
        min_score=digest_min_score, limit_per_topic=fetch_limit,
        exclude_source_ids=exclude_source_ids))
    if source_soft_cap is None:
        return by_topic
    return {t: _cap_per_source(rows, source_soft_cap, pool_per_topic) for t, rows in by_topic.items()}

def _normalize_run_key(uk_date: str | None, ref_ms: int, suffix: str) -> tuple[str, str]:
    """Return (run_key, plain_date) accepting either YYYY-MM-DD or the full suffixed key."""
    raw = (uk_date or ms_to_uk_date(ref_ms)).strip()
    return (raw, raw[: -len(suffix)]) if raw.endswith(suffix) else (f"{raw}{suffix}", raw)

_FALLBACK_BRIEFS_PER_TOPIC = 3

def _fallback_plan(by_topic: dict[str, list[dict[str, Any]]], min_per_topic: int) -> list[EveningStoryPlanItem]:
    """Selection-LLM failure plan: deep rows first, then briefs. Every item is flagged rule_only so any
    item that normalize_plan demotes/reorders into the brief tier still makes zero LLM calls (deep ignores it)."""
    deep_n = max(1, min_per_topic)
    items: list[EveningStoryPlanItem] = []
    for topic in ACTIVE_TOPICS:
        rows = by_topic.get(topic) or []
        items.extend(_deterministic_item(topic, row).model_copy(update={"rule_only": True})
                     for row in rows[:deep_n])
        items.extend(_deterministic_item(topic, row).model_copy(update={"tier": "brief", "rule_only": True})
                     for row in rows[deep_n: deep_n + _FALLBACK_BRIEFS_PER_TOPIC])
    return items

def _degraded_fields(item: EveningStoryPlanItem, local_entries: list[dict[str, Any]]) -> dict[str, Any]:
    summaries = [str(row.get("summary_zh") or row.get("raw_text") or "").strip() for row in local_entries]
    facts = " ".join(part for part in summaries if part)[:1200]
    return {"headline": item.headline_hint, "verified_facts": facts or "暂无足够可核实的细节，详见原文链接。",
            "perspectives": "", "community_and_experts": "", "storyline_key": item.storyline_key}

async def _story_dossier(
    *, llm_client: LLMClient, target_date: str, item: EveningStoryPlanItem, local_entries: list[dict[str, Any]],
    enriched: dict[str, list[dict[str, Any]]], morning_context: dict[str, Any] | None, ref_ms: int,
) -> dict[str, Any]:
    """Build one dossier, degrading only this story on any LLM failure."""
    try:
        sys_p, usr_p = build_story_dossier_prompts(
            uk_date=target_date, plan_item=item, local_entries=local_entries,
            enriched=enriched, morning_context=morning_context, now_ms=ref_ms,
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
            "storyline_key": dossier.storyline_key or item.storyline_key,
            "visual_blocks": dossier.visual_blocks}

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
) -> list[dict[str, Any]]:
    semaphore = asyncio.Semaphore(max(1, int(concurrency)))
    results: list[dict[str, Any] | None] = [None] * len(items)

    async def run_one(index: int, item: EveningStoryPlanItem) -> None:
        async with semaphore:
            results[index] = await _story_dossier(
                llm_client=llm_client, target_date=target_date, item=item,
                local_entries=[entries_by_id[i] for i in item.entry_ids if i in entries_by_id],
                enriched=enriched_by_index.get(index) or {},
                morning_context=_morning_context(item, morning_stories), ref_ms=ref_ms,
            )
            _safe_progress(on_progress)

    async with asyncio.TaskGroup() as group:
        for idx, plan_item in enumerate(items):
            group.create_task(run_one(idx, plan_item))
    return [fields for fields in results if fields is not None]

def _render_story_block(story: dict[str, Any]) -> list[str]:
    if str(story.get("tier") or "deep") == "brief":
        return [f"<b>[{story['story_code']}] {_esc(story['headline'])}</b> <i>(简讯)</i>",
                f"<b>简讯：</b>{_esc(story['facts_text'])}"]
    tags = (" <i>(早报追踪升级)</i>" if story.get("upgraded_from_morning") else "") + (" <i>(GitHub 前沿项目)</i>" if story.get("is_github_spotlight") else "")
    blocks = [f"<b>[{story['story_code']}] {_esc(story['headline'])}</b>{tags}",
              f"<b>事实：</b>{_esc(story['facts_text'])}"]
    if str(story.get("perspectives_text") or "").strip():
        blocks.append(f"<b>立场：</b>{_esc(story['perspectives_text'])}")
    if str(story.get("community_text") or "").strip():
        blocks.append(f"<b>社区与大佬：</b>{_esc(story['community_text'])}")
    return blocks

def _topic_chunks(topic: str, position: int, target_date: str, rows: list[dict[str, Any]]) -> list[str]:
    label = _esc(TOPIC_LABELS.get(topic, topic))
    if not rows:
        return [f"<b>【{label}】晚报 · {_esc(target_date)}</b>\n今日暂无高信号更新。"]
    header = f"<b>【{label}】晚报 · {_esc(target_date)}</b> ({position}/4)"
    blocks = [block for story in rows for block in _render_story_block(story)]
    refs = [
        f"• <code>[{story['story_code']}]</code> "
        + " · ".join(format_html_link(label, url) for label, url in story["links"])
        for story in rows if story.get("links")
    ]
    if refs:
        blocks.append("<b>参考链接：</b>\n" + "\n".join(refs))
    blocks.append("<i>💬 回复 /ask E1 可针对任意条目深入追问</i>")
    if len(header) + sum(len(block) + 2 for block in blocks) <= 3800:
        return ["\n\n".join([header, *blocks])]
    return split_telegram_html(blocks, header=header, max_chars=3800)

def _render_markdown(run_key: str, stories: list[dict[str, Any]]) -> str:
    lines = [f"# Intel Hub Evening Deep Digest — {run_key} (20:00 UK)", ""]
    for topic in ACTIVE_TOPICS:
        rows = [story for story in stories if story["topic"] == topic]
        if not rows:
            continue
        lines.extend([f"## {TOPIC_LABELS.get(topic, topic)} (`{topic}`)", ""])
        for story in rows:
            if str(story.get("tier") or "deep") == "brief":
                lines.extend([f"### [{story['story_code']}] {story['headline']} (简讯)",
                              f"- **简讯**: {story['facts_text']}"])
                first_link = (story.get("links") or [None])[0]
                url = first_link[1] if isinstance(first_link, (list, tuple)) and len(first_link) == 2 else None
                if not url and story.get("web_sources"):
                    url = (story["web_sources"][0] or {}).get("url")
                valid = safe_http_url(str(url or ""))
                if valid:
                    lines.append(f"- **原文**: [原文链接]({valid})")
                lines.append("")
                continue
            lines.extend([f"### [{story['story_code']}] {story['headline']}", f"- **事实**: {story['facts_text']}"]
                         + ([f"- **立场**: {story['perspectives_text']}"] if story.get("perspectives_text") else [])
                         + ([f"- **社区与大佬**: {story['community_text']}"] if story.get("community_text") else []))
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"

def _render_existing_pending(target_date: str, existing: dict[str, Any]) -> dict[str, Any]:
    md_body, raw_chunks = str(existing.get("digest_markdown") or ""), existing.get("telegram_chunks_json")
    chunks: list[str] = []
    if raw_chunks:
        try:
            parsed = json.loads(str(raw_chunks))
            chunks = [str(item) for item in parsed if str(item).strip()] if isinstance(parsed, list) else []
        except (TypeError, ValueError):
            logger.warning("Digest %s has invalid telegram_chunks_json; falling back to markdown", target_date)
    if not chunks:
        chunks = split_telegram_html([html.escape(line, quote=True) for line in md_body.splitlines() if line.strip()])
    return {"status": "synthesized_pending_send", "uk_date": target_date,
            "entry_count": int(existing.get("item_count") or 0), "digest_markdown": md_body,
            "archive_path": str(existing.get("archive_path") or ""), "telegram_chunks": chunks,
            "sent_chunks": int(existing.get("sent_chunks") or 0),
            "html_archive_path": str(existing.get("html_archive_path") or "") or None,
            "telegram_doc_sent": int(existing.get("telegram_doc_sent") or 0)}

def _resume_existing_digest(existing: dict[str, Any] | None, run_key: str) -> dict[str, Any] | None:
    """Return a resumable/already-sent result for rows that must not be overwritten."""
    if not existing:
        return None
    if existing.get("status") == "SENT":
        return {"status": "already_sent", "uk_date": run_key, "entry_count": existing.get("item_count", 0),
                "telegram_chunks": [], "sent_chunks": int(existing.get("sent_chunks") or 0)}
    if existing.get("status") == "SYNTHESIZED" or int(existing.get("sent_chunks") or 0) > 0:
        return _render_existing_pending(run_key, existing)
    return None

async def _legacy_pm_resume(digest_repo: Any, plain_date: str) -> dict[str, Any] | None:
    """Resume a pre-v0.2.0 YYYY-MM-DD SYNTHESIZED row so schedulers can drain it."""
    legacy = await digest_repo.get_digest(plain_date)
    if not legacy or legacy.get("status") == "SENT":
        return None
    if legacy.get("status") == "SYNTHESIZED" or int(legacy.get("sent_chunks") or 0) > 0:
        return _render_existing_pending(plain_date, legacy)
    return None

async def _finalize_evening(
    *, run_key: str, target_date: str, ref_ms: int, stories: list[dict[str, Any]],
    resolved_entries: dict[int, dict[str, Any]], story_repo: Any | None,
    digest_repo: Any, markdown_archive: Any, enrichment_stats: dict[str, Any],
    html_briefing_enabled: bool = True, html_embed_fonts: bool = True,
    html_evening_images_enabled: bool = False, html_evening_max_photos: int = 6,
    llm_client: LLMClient | None = None, concurrency: int = 3,
    enriched_by_code: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
    fonts_dir: Path | None = None, raw_repo: Any | None = None,
    html_bilingual_enabled: bool = True, phase_deadline_mono: float | None = None) -> dict[str, Any]:
    full_md = _render_markdown(run_key, stories)
    archive_path = markdown_archive.write_daily(run_key, full_md)
    full_chunks = [chunk for position, topic in enumerate(ACTIVE_TOPICS, start=1)
                   for chunk in _topic_chunks(topic, position, target_date, [s for s in stories if s["topic"] == topic])]
    chunks, html_path = full_chunks, None
    if html_briefing_enabled:
        funnel = await build_funnel_stats(
            raw_repo, window_hours=24, selected_count=len(stories), since_ms=ref_ms - 24 * 3_600_000)
        photos_by_code: dict[str, dict[str, Any]] = {}
        if (
            html_evening_images_enabled and html_evening_max_photos > 0 and llm_client is not None
            and callable(getattr(markdown_archive, "write_html", None))
        ):
            deep_only = [s for s in stories if str(s.get("tier") or "deep") != "brief"]
            photos_by_code = await curate_evening_photos(
                llm_client=llm_client, stories=deep_only, entries_by_id=resolved_entries,
                enriched_by_code=enriched_by_code or {}, target_date=target_date,
                max_photos=html_evening_max_photos, concurrency=concurrency)
        chunks, html_path = await render_evening_issue(
            run_key=run_key, target_date=target_date, stories=stories,
            entries_by_id=resolved_entries, funnel_stats=funnel, fonts_dir=fonts_dir,
            embed_fonts=html_embed_fonts, archive=markdown_archive, fallback_chunks=full_chunks,
            photos_by_code=photos_by_code, bilingual_enabled=html_bilingual_enabled,
            llm_client=llm_client, concurrency=concurrency, phase_deadline_mono=phase_deadline_mono)
    if story_repo is not None:
        await story_repo.replace_run_stories(run_key, target_date, "evening", stories)
    cited_ids = list(dict.fromkeys(int(i) for story in stories for i in story["entry_ids"]))
    published = [int(resolved_entries[i].get("published_at_ms") or ref_ms) for i in cited_ids if i in resolved_entries]
    await digest_repo.commit_synthesized_digest(
        uk_date=run_key, window_start_ms=min(published) if published else ref_ms,
        window_end_ms=max(published) if published else ref_ms, entry_ids=cited_ids,
        digest_markdown=full_md, archive_path=str(archive_path),
        telegram_chunks=chunks, created_at_ms=ref_ms, claim_entries=True,
        html_archive_path=str(html_path) if html_path is not None else None)
    result: dict[str, Any] = {"status": "synthesized", "uk_date": run_key, "entry_count": len(cited_ids),
                              "digest_markdown": full_md, "archive_path": str(archive_path),
                              "telegram_chunks": chunks, "sent_chunks": 0, "enrichment_stats": enrichment_stats}
    if html_path is not None:
        result["html_archive_path"] = str(html_path)
        result["telegram_doc_sent"] = 0
    return result

async def _empty_digest_result(
    *, run_key: str, target_date: str, window_start_ms: int, ref_ms: int, digest_min_score: int,
    digest_repo: Any, markdown_archive: Any) -> dict[str, Any]:
    quiet_md = f"# Intel Hub Evening Deep Digest — {run_key} (20:00 UK)\n\n今日暂无达到阈值（score >= {digest_min_score}）的新高信号条目。\n"
    archive_path = markdown_archive.write_daily(run_key, quiet_md)
    chunks = [f"<b>Intel Hub 晚报 ({_esc(target_date)})</b>\n今日暂无高信号条目。"]
    await digest_repo.commit_synthesized_digest(
        uk_date=run_key, window_start_ms=window_start_ms, window_end_ms=ref_ms,
        entry_ids=[], digest_markdown=quiet_md, archive_path=str(archive_path),
        telegram_chunks=chunks, created_at_ms=ref_ms, claim_entries=True)
    return {"status": "empty", "uk_date": run_key, "entry_count": 0, "digest_markdown": quiet_md,
            "archive_path": str(archive_path), "telegram_chunks": chunks, "sent_chunks": 0}

async def _load_local_entries(
    intel_repo: Any, selected: list[EveningStoryPlanItem], entries_by_id: dict[int, dict[str, Any]]
) -> dict[int, dict[str, Any]]:
    ids = list(dict.fromkeys(int(i) for item in selected for i in item.entry_ids))
    fetch, hydrated = getattr(intel_repo, "get_entries_with_raw", None), dict(entries_by_id)
    if fetch is None or not ids:
        return hydrated
    try:
        for row in await fetch(ids):
            hydrated[int(row["id"])] = row
    except Exception as exc:  # raw hydration is best-effort; summaries still render
        logger.warning("get_entries_with_raw failed; using hydrated summaries: %s", type(exc).__name__)
    return hydrated

async def _yesterday_evening_context(
    *, story_repo: Any | None, digest_repo: Any, ref_ms: int, run_key: str, target_date: str,
) -> tuple[list[dict[str, Any]], int | None]:
    """Load yesterday evening stories (excluding today's run/date) and yesterday's digest cutoff."""
    fetch = getattr(story_repo, "list_recent_stories", None) if story_repo is not None else None
    if not callable(fetch):
        return [], None
    rows = await fetch(since_ms=ref_ms - 36 * 3_600_000, edition="evening", limit=30)
    filtered = [r for r in (rows or []) if isinstance(r, dict) and r.get("run_key") != run_key
                and str(r.get("uk_date") or "") < target_date]
    ykey = f"{ms_to_uk_date(ref_ms - 24 * 3_600_000)}-pm"
    yrow = await digest_repo.get_digest(ykey)
    cutoff = int(yrow["created_at_ms"]) if yrow and yrow.get("created_at_ms") is not None else None
    return filtered, cutoff


async def _select_plan(
    llm_client: LLMClient, target_date: str, by_topic: dict[str, list[dict[str, Any]]],
    morning_stories: list[dict[str, Any]], *, min_per_topic: int, max_per_topic: int, max_total: int, ref_ms: int,
    deep_max_per_topic: int | None = None, brief_max_per_topic: int | None = None,
    deep_max_total: int | None = None, exclude_ids: Any = (),
    yesterday_stories: list[dict[str, Any]] | None = None, yesterday_cutoff_ms: int | None = None,
) -> list[EveningStoryPlanItem]:
    brief_max = brief_max_per_topic if brief_max_per_topic is not None else max_per_topic
    sys_p, usr_p = build_evening_selection_prompts(
        uk_date=target_date, by_topic=by_topic, morning_stories=morning_stories,
        min_per_topic=min_per_topic, max_per_topic=max_per_topic, max_total=max_total, now_ms=ref_ms,
        yesterday_stories=yesterday_stories or [],
        brief_max_per_topic=brief_max,
    )
    try:
        plan = await llm_client.complete_json(
            stage="digest_select", system_prompt=sys_p, user_prompt=usr_p,
            schema_cls=EveningSelectionPlan, max_tokens=20480,
        )
        # rule_only is code-only (selection fallback); never trust it from LLM JSON.
        raw_items = [item.model_copy(update={"rule_only": False}) for item in plan.stories]
        if not raw_items:
            logger.warning("Evening selection plan empty/invalid; using deterministic fallback")
            raw_items = _fallback_plan(by_topic, min_per_topic)
    except _LLM_FAILURES as exc:
        logger.warning("Evening selection fallback (%s): %s", type(exc).__name__, exc)
        raw_items = _fallback_plan(by_topic, min_per_topic)
    entries_by_id = {int(row["id"]): row for rows in by_topic.values() for row in rows}
    demoted_ids: set[int] = set()
    if yesterday_cutoff_ms is not None:  # no yesterday digest cutoff -> skip deterministic demotion
        raw_items, demoted_ids = demote_stale(
            raw_items, yesterday_stories or [], entries_by_id, cutoff_ms=yesterday_cutoff_ms)
    merged_exclude = {int(i) for i in (exclude_ids or ())} | set(demoted_ids)
    return normalize_plan(
        raw_items, by_topic, entries_by_id=entries_by_id, min_per_topic=min_per_topic,
        deep_max_per_topic=deep_max_per_topic if deep_max_per_topic is not None else max_per_topic,
        brief_max_per_topic=brief_max,
        deep_max_total=deep_max_total if deep_max_total is not None else max_total,
        max_total=max_total, exclude_ids=merged_exclude)

def _build_stories(
    selected: list[EveningStoryPlanItem], dossiers: list[dict[str, Any]],
    resolved_entries: dict[int, dict[str, Any]], enriched: dict[int, dict[str, list[dict[str, Any]]]],
    enrichment_stats: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    per_story = (enrichment_stats or {}).get("per_story") or {}
    stories: list[dict[str, Any]] = []
    for idx, (item, fields) in enumerate(zip(selected, dossiers), start=1):
        local = [resolved_entries[i] for i in item.entry_ids if i in resolved_entries]
        links = _story_links(local, enriched.get(idx - 1) or {})
        stories.append({
            "story_code": f"E{idx}", "topic": item.topic, "tier": "deep", "headline": str(fields["headline"])[:160],
            "facts_text": str(fields["verified_facts"])[:2500],
            "perspectives_text": str(fields["perspectives"])[:2500],
            "community_text": str(fields["community_and_experts"])[:2000], "entry_ids": item.entry_ids,
            "storyline_key": str(fields.get("storyline_key") or item.storyline_key)[:80],
            "upgraded_from_morning": bool(item.upgraded_from_morning),
            "is_github_spotlight": bool(item.is_github_spotlight),
            "visual_blocks": fields.get("visual_blocks") or {},
            "web_sources": [{"label": label, "url": url} for label, url in links], "links": links,
            "fact_query": item.fact_query, "community_query": item.community_query,
            "expert_query": item.expert_query, "enrichment_stats": per_story.get(idx - 1) or {}})
    return stories

def _split_and_code(
    deep_stories: list[dict[str, Any]], brief_stories: list[dict[str, Any]],
    deep_enriched: dict[int, dict[str, list[dict[str, Any]]]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, list[dict[str, Any]]]]]:
    """Capture enriched buckets by provisional code, merge per topic (deep first), renumber E1..En."""
    enriched_pre = {s["story_code"]: deep_enriched.get(i) or {} for i, s in enumerate(deep_stories)}
    bucket_by_id = {id(s): enriched_pre[s["story_code"]] for s in deep_stories}
    merged = sorted(
        deep_stories + brief_stories,
        key=lambda s: (ACTIVE_TOPICS.index(s["topic"]), s.get("tier") == "brief"))
    for idx, story in enumerate(merged, start=1):
        story["story_code"] = f"E{idx}"
    enriched_by_code = {s["story_code"]: bucket_by_id[id(s)] for s in deep_stories}
    return merged, enriched_by_code


async def _produce_evening_stories(
    *, llm_client: LLMClient, target_date: str, selected: list[EveningStoryPlanItem],
    resolved_entries: dict[int, dict[str, Any]], web_search: Any | None, tavily_budget: int,
    concurrency: int, on_progress: Callable[[], None] | None,
    morning_stories: list[dict[str, Any]], ref_ms: int,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, list[dict[str, Any]]]], dict[str, Any]]:
    """Deep path (enrich + dossiers) first, then briefs serially; only deep carries enrichment."""
    deep_items = [i for i in selected if str(getattr(i, "tier", "deep") or "deep") != "brief"]
    brief_items = [i for i in selected if str(getattr(i, "tier", "deep") or "deep") == "brief"]
    enriched, enrichment_stats = await enrich_evening_stories(
        web_search=web_search, plan_items=deep_items, max_total_calls=tavily_budget,
        concurrency=concurrency, on_progress=on_progress)
    dossiers = await _run_dossiers(
        llm_client=llm_client, target_date=target_date, items=deep_items, entries_by_id=resolved_entries,
        enriched_by_index=enriched, morning_stories=morning_stories, concurrency=concurrency,
        on_progress=on_progress, ref_ms=ref_ms)
    if len(dossiers) != len(deep_items):
        raise RuntimeError(f"Evening dossier count mismatch: {len(dossiers)}/{len(deep_items)}")
    deep_stories = _build_stories(deep_items, dossiers, resolved_entries, enriched, enrichment_stats)
    brief_stories = await run_briefs(
        llm_client=llm_client, target_date=target_date, items=brief_items,
        entries_by_id=resolved_entries, concurrency=concurrency,
        on_progress=on_progress, ref_ms=ref_ms)
    brief_fallbacks = [bool((s.get("enrichment_stats") or {}).get("brief_fallback")) for s in brief_stories]
    enrichment_stats = {**enrichment_stats, "brief_total": len(brief_stories),
                        "brief_fallback_total": sum(brief_fallbacks)}
    stories, enriched_by_code = _split_and_code(deep_stories, brief_stories, enriched)
    return stories, enriched_by_code, enrichment_stats


async def run_daily_digest(
    *, llm_client: LLMClient, intel_repo: Any, digest_repo: Any, markdown_archive: Any,
    story_repo: Any | None = None, web_search: Any | None = None, digest_min_score: int = 6,
    uk_date: str | None = None, now_ms: int | None = None, tavily_budget: int = 44,
    min_per_topic: int = 2, max_per_topic: int = 3, max_total_stories: int = 12,
    concurrency: int = 3, on_progress: Callable[[], None] | None = None,
    candidate_pool_per_topic: int = 40, exclude_source_ids: tuple[str, ...] = (),
    html_briefing_enabled: bool = True, html_embed_fonts: bool = True,
    html_evening_images_enabled: bool = False, html_evening_max_photos: int = 6,
    fonts_dir: Path | None = None, raw_repo: Any | None = None, deep_max_per_topic: int | None = None,
    brief_max_per_topic: int | None = None, deep_max_total: int | None = None, exclude_entry_ids: Any = (),
    source_soft_cap: int | None = None,
    html_bilingual_enabled: bool = True, phase_deadline_mono: float | None = None,
) -> dict[str, Any]:
    """Run the 20:00 UK Evening Deep Digest with crash-safe 2-phase commit."""
    ref_ms = now_ms if now_ms is not None else now_utc_ms()
    run_key, target_date = _normalize_run_key(uk_date, ref_ms, "-pm")
    existing = await digest_repo.get_digest(run_key)
    resumed = _resume_existing_digest(existing, run_key)
    if resumed is None and existing is None:
        resumed = await _legacy_pm_resume(digest_repo, target_date)
    if resumed is not None:
        return resumed

    by_topic = await _load_candidate_pool(
        intel_repo, digest_min_score=digest_min_score, pool_per_topic=candidate_pool_per_topic,
        exclude_source_ids=exclude_source_ids, source_soft_cap=source_soft_cap)
    entries_by_id = {int(row["id"]): row for rows in by_topic.values() for row in rows}
    if not entries_by_id:
        return await _empty_digest_result(
            run_key=run_key, target_date=target_date, window_start_ms=ref_ms - 24 * 3_600_000,
            ref_ms=ref_ms, digest_min_score=digest_min_score,
            digest_repo=digest_repo, markdown_archive=markdown_archive)
    morning_stories = await story_repo.list_stories_for_run(f"{target_date}-am") if story_repo is not None else []
    yesterday_rows, yesterday_cutoff_ms = await _yesterday_evening_context(
        story_repo=story_repo, digest_repo=digest_repo, ref_ms=ref_ms,
        run_key=run_key, target_date=target_date)
    selected = await _select_plan(llm_client, target_date, by_topic, morning_stories,
        min_per_topic=min_per_topic, max_per_topic=max_per_topic, max_total=max_total_stories, ref_ms=ref_ms,
        deep_max_per_topic=deep_max_per_topic, brief_max_per_topic=brief_max_per_topic,
        deep_max_total=deep_max_total, exclude_ids=exclude_entry_ids,
        yesterday_stories=yesterday_rows, yesterday_cutoff_ms=yesterday_cutoff_ms)
    _safe_progress(on_progress)
    resolved_entries = await _load_local_entries(intel_repo, selected, entries_by_id)
    stories, enriched_by_code, enrichment_stats = await _produce_evening_stories(
        llm_client=llm_client, target_date=target_date, selected=selected,
        resolved_entries=resolved_entries, web_search=web_search, tavily_budget=tavily_budget,
        concurrency=concurrency, on_progress=on_progress,
        morning_stories=morning_stories, ref_ms=ref_ms)
    return await _finalize_evening(
        run_key=run_key, target_date=target_date, ref_ms=ref_ms, stories=stories,
        resolved_entries=resolved_entries, story_repo=story_repo, digest_repo=digest_repo,
        markdown_archive=markdown_archive, enrichment_stats=enrichment_stats,
        html_briefing_enabled=html_briefing_enabled, html_embed_fonts=html_embed_fonts,
        html_evening_images_enabled=html_evening_images_enabled,
        html_evening_max_photos=html_evening_max_photos,
        llm_client=llm_client, concurrency=concurrency, enriched_by_code=enriched_by_code,
        fonts_dir=fonts_dir, raw_repo=raw_repo,
        html_bilingual_enabled=html_bilingual_enabled, phase_deadline_mono=phase_deadline_mono)
