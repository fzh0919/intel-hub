"""The weekly review: picks the week's material, has it written and checks the result (L4)."""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from src.common.schemas import WeeklyReview
from src.common.text_norm import first_sentence
from src.common.time_utils import ms_to_uk_date, ms_to_uk_week_key, now_utc_ms, uk_window_start_ms
from src.common.topics import TOPIC_FALLBACK
from src.pipeline.briefing_html import embedded_font_css
from src.pipeline.evidence import supported_text
from src.pipeline.html_options import DEFAULT_HTML_OPTIONS, HtmlOptions
from src.pipeline.llm_client import LLMClient
from src.pipeline.weekly_prompts import build_weekly_prompts
from src.pipeline.weekly_render import render_markdown, render_page, render_telegram

logger = logging.getLogger(__name__)

_MAX_STORIES = 60
_THREADS = 3
_EDITIONS = {"am": "早", "pm": "晚"}


def _stories_from_digests(daily_digests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    stories = []
    for row in daily_digests:
        digest_md = str(row.get("digest_markdown") or "")
        uk_date = str(row.get("uk_date") or "")
        stories.append({
            "uk_date": uk_date,
            "story_code": "",
            "topic": "general",
            "headline": f"Daily digest {uk_date}".strip(),
            "storyline_key": "",
            "facts_text": digest_md[:2000],
        })
    return stories


def _sample_across_days(stories: list[dict[str, Any]], limit: int = _MAX_STORIES) -> list[dict[str, Any]]:
    """Return stories in chronological order, giving every day of the week an equal share."""
    ordered = sorted(stories, key=lambda row: (
        str(row.get("uk_date") or ""), int(row.get("created_at_ms") or 0), int(row.get("id") or 0)))
    seen_per_day: Counter[str] = Counter()
    ranked: list[tuple[int, int]] = []
    for position, row in enumerate(ordered):
        day = str(row.get("uk_date") or "")
        ranked.append((seen_per_day[day], position))
        seen_per_day[day] += 1
    return [ordered[position] for position in sorted(position for _, position in sorted(ranked)[:limit])]


async def _load_weekly_stories(
    story_repo: Any | None, digest_repo: Any, *, since_ms: int, since_uk_date: str
) -> list[dict[str, Any]]:
    stories: list[dict[str, Any]] = []
    if story_repo is not None:
        try:
            stories = await story_repo.list_recent_stories(
                since_ms=since_ms, edition="evening", limit=100, tier="deep"
            )
        except Exception as exc:  # story table may predate this deploy; daily digests still suffice
            logger.warning("list_recent_stories failed; falling back to digests: %s", type(exc).__name__)
    if stories:
        return stories
    lister = getattr(digest_repo, "list_recent_digests", None)
    if lister is None:
        return []
    return _stories_from_digests(await lister(since_uk_date=since_uk_date, limit=7))


def _source(row: dict[str, Any], urls: dict[int, str]) -> dict[str, Any]:
    """Describe a briefing story the way the reader can look it up."""
    run_key, code = str(row.get("run_key") or ""), str(row.get("story_code") or "")
    day, edition = str(row.get("uk_date") or run_key)[:10], _EDITIONS.get(run_key[11:], "晚")
    originals = [str(item.get("url") or "") for item in row.get("web_sources") or [] if isinstance(item, dict)]
    originals += [urls.get(int(entry_id), "") for entry_id in row.get("entry_ids") or []]
    return {
        "label": f"{day[5:]} {edition} {code}".strip(), "code": code if run_key else "", "run_key": run_key,
        "url": next(filter(None, originals), "")}


def _statements(previous: dict[str, Any] | None) -> dict[str, str]:
    """Return what the previous review committed itself to, each with an id to answer to."""
    try:
        review = json.loads(str((previous or {}).get("review_json") or "{}"))
    except ValueError:
        return {}
    texts = [str(row.get("text") or "") for row in review.get("outlook") or []]
    texts += [str(row.get("judgement") or "") for row in review.get("threads") or []]
    return {f"P{index}": text for index, text in enumerate(filter(None, texts), start=1)}


def _fallback_threads(stories: Sequence[dict[str, Any]], taken: Iterable[str]) -> list[dict[str, Any]]:
    """Tell the storylines that came up most often in the words of the daily briefings."""
    by_line: dict[str, list[dict[str, Any]]] = {}
    for row in stories:
        by_line.setdefault(str(row.get("storyline_key") or row.get("headline") or ""), []).append(row)
    used = set(taken)
    ranked = sorted(by_line.values(), key=len, reverse=True)
    return [{
        "topic": rows[-1].get("topic") or TOPIC_FALLBACK, "title": str(rows[-1].get("headline") or "")[:120],
        "story": "\n".join(first_sentence(str(row.get("facts_text") or row.get("headline") or ""), 200) for row in rows[-5:]),
        "judgement": "", "sources": [row["_source"] for row in rows[-5:]],
    } for rows in ranked if not used & {row["_source"]["label"] for row in rows}]


def _checked_review(
    result: WeeklyReview, *, stories: dict[str, dict[str, Any]], entries: dict[str, dict[str, Any]], statements: dict[str, str]
) -> dict[str, Any]:
    """Keep only what the week's sources carry, and answer for every earlier statement."""
    known = {key: row["_source"] for key, row in {**stories, **entries}.items()}
    texts = [
        str(row.get(key) or "") for row in [*stories.values(), *entries.values()]
        for key in ("headline", "facts_text", "perspectives_text", "title_zh", "summary_zh")]

    def cited(ids: Sequence[str]) -> list[dict[str, Any]]:
        return [known[key] for key in dict.fromkeys(ids) if key in known]

    changed = [{"text": supported_text(row.text, texts), "sources": cited(row.sources)} for row in result.changed]
    threads: list[dict[str, Any]] = [{
        "topic": row.topic, "title": supported_text(row.title, texts) or row.title, "story": supported_text(row.story, texts),
        "judgement": supported_text(row.judgement, texts), "sources": cited(row.sources)} for row in result.threads]
    threads = [row for row in threads if row["story"] and row["sources"]][:_THREADS]
    taken = [source["label"] for row in threads for source in row["sources"]]
    threads += _fallback_threads(list(stories.values()), taken)[: _THREADS - len(threads)]
    answers = {row.statement: row for row in result.checks}
    checks = []
    for key, text in statements.items():
        answer = answers.get(key)
        sources = cited(answer.sources) if answer else []
        note = supported_text(answer.note, texts) if answer else ""
        settled = answer is not None and bool(sources) and bool(note or answer.verdict == "right")
        checks.append({
            "text": text, "verdict": answer.verdict if answer and settled else "open", "note": note if settled else "",
            "sources": sources if settled else []})
    return {
        "headline": supported_text(result.headline, texts) or (threads[0]["title"] if threads else "本周回顾"),
        "changed": [row for row in changed if row["text"] and row["sources"]][:5], "threads": threads, "checks": checks,
        "outlook": [{"text": row.text, "by": row.by} for row in result.outlook][:5]}


def _stored_weekly_result(existing: dict[str, Any], week_key: str) -> dict[str, Any] | None:
    try:
        chunks = json.loads(str(existing.get("telegram_chunks_json") or "[]"))
    except ValueError:
        return None
    if not isinstance(chunks, list) or not chunks:
        return None
    return {
        "status": "synthesized", "week_key": week_key, "item_count": int(existing.get("item_count") or 0),
        "review_markdown": str(existing.get("review_markdown") or ""), "archive_path": str(existing.get("archive_path") or ""),
        "telegram_chunks": [str(item) for item in chunks], "html_archive_path": existing.get("html_archive_path"),
        "sent_chunks": int(existing.get("sent_chunks") or 0), "telegram_doc_sent": bool(existing.get("telegram_doc_sent"))}


async def _save(
    digest_repo: Any, archive: Any, *, week_key: str, status: str, markdown: str, chunks: list[str], item_count: int,
    review: dict[str, Any] | None = None, html_path: Path | None = None,
) -> dict[str, Any]:
    archive_path = str(archive.write_weekly(week_key, markdown))
    page = str(html_path) if html_path else None
    await digest_repo.save_weekly_review(
        week_key=week_key, item_count=item_count, review_markdown=markdown, archive_path=archive_path,
        telegram_chunks=chunks, review=review, html_archive_path=page)
    return {
        "status": status, "week_key": week_key, "item_count": item_count, "review_markdown": markdown,
        "archive_path": archive_path, "telegram_chunks": chunks, "html_archive_path": page, "review": review}


async def _write_page(
    archive: Any, week_key: str, review: dict[str, Any], markdown: str, item_count: int, options: HtmlOptions
) -> Path | None:
    if not options.enabled:
        return None
    try:
        heading = f"{review['headline']} {' '.join(row['title'] for row in review['threads'])}"
        css = await embedded_font_css(heading, markdown, options.fonts_dir, options.embed_fonts)
        path: Path = archive.write_html(week_key, render_page(
            week_key, review, font_css=css, bot_username=options.bot_username, item_count=item_count))
        return path
    except Exception as exc:  # the messages carry the review on their own
        logger.warning("Weekly HTML failed; sending messages only: %s", type(exc).__name__)
        return None


async def _load_material(
    intel_repo: Any, story_repo: Any | None, digest_repo: Any, *, ref_ms: int, min_score: int
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Return the week's stories and leading entries, each under the id the model cites it by."""
    since_ms = uk_window_start_ms(days_back=7, reference_ms=ref_ms)
    entries = await intel_repo.fetch_recent_for_weekly(since_ms=since_ms, min_score=min_score, limit=40)
    stories = _sample_across_days(await _load_weekly_stories(
        story_repo, digest_repo, since_ms=since_ms, since_uk_date=ms_to_uk_date(since_ms)))
    urls = {int(row["id"]): str(row.get("url") or "") for row in entries}
    return (
        {f"S{index}": {**row, "_source": _source(row, urls)} for index, row in enumerate(stories, start=1)},
        {f"N{index}": {**row, "_source": {"label": str(row.get("title_zh") or "")[:60], "url": row.get("url") or ""}}
         for index, row in enumerate(entries, start=1)})


async def run_weekly_meta(
    *, llm_client: LLMClient, intel_repo: Any, digest_repo: Any, markdown_archive: Any, story_repo: Any | None = None,
    week_key: str | None = None, min_score: int = 6, now_ms: int | None = None, options: HtmlOptions = DEFAULT_HTML_OPTIONS,
) -> dict[str, Any]:
    """Write the review of a week once; asking again returns the stored one until it is delivered."""
    ref_ms = now_ms if now_ms is not None else now_utc_ms()
    week = week_key or ms_to_uk_week_key(ref_ms)
    existing = await digest_repo.get_weekly_review(week)
    if existing and existing.get("telegram_sent_at_ms"):
        return {"status": "already_sent", "week_key": week, "telegram_chunks": []}
    if existing and (stored := _stored_weekly_result(existing, week)):
        return stored
    stories, entries = await _load_material(intel_repo, story_repo, digest_repo, ref_ms=ref_ms, min_score=min_score)
    if not entries and not stories:
        text = f"过去 7 天没有达到 {min_score} 分的内容。"
        return await _save(
            digest_repo, markdown_archive, week_key=week, status="empty", item_count=0,
            markdown=f"# Intel Hub 周报 {week}\n\n{text}\n", chunks=[f"<b>Intel Hub 周报 · {week}</b>\n{text}"])
    statements = _statements(await digest_repo.get_previous_weekly(week))
    system, user = build_weekly_prompts(
        week_key=week, stories=stories, entries=entries, statements=statements, now_ms=ref_ms)
    result = await llm_client.complete_json(
        stage="weekly_meta", system_prompt=system, user_prompt=user, schema_cls=WeeklyReview, max_tokens=30720)
    review = _checked_review(result, stories=stories, entries=entries, statements=statements)
    markdown = render_markdown(week, review)
    page = await _write_page(markdown_archive, week, review, markdown, len(entries), options)
    return await _save(
        digest_repo, markdown_archive, week_key=week, status="synthesized", markdown=markdown, item_count=len(entries),
        chunks=render_telegram(week, review, has_page=page is not None), review=review, html_path=page)
