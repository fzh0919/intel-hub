"""Check briefing stories against their sources: numbers and independent publishers (L4).

Both checks are done by code after writing, because a model that invents a number will also vouch for it.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel

from src.engine.preferences import followed_label, is_muted
from src.common.fingerprint import is_reprint
from src.common.leans import lean_of, note_of
from src.common.numbers import Quantity, find_quantities, is_supported, source_quantities, unsupported
from src.common.text_norm import first_sentence

logger = logging.getLogger(__name__)

NUMBER_NOTE = "（数字未能核对）"
_SENTENCE_RE = re.compile(r"[^。！？!?；;\n]*[。！？!?；;\n]+|[^。！？!?；;\n]+$")
_ASIDE_RE = re.compile(r"[（(][^（）()]*[）)]")
_DISCUSSION_TYPES = frozenset({"hn", "reddit"})
_DISCUSSION_HOSTS = frozenset({"reddit.com", "ycombinator.com", "lobste.rs"})
_SHARED_SUFFIXES = frozenset({"co", "com", "org", "net", "gov", "ac", "edu"})
_LABELS = {
    "multiple": ("多源印证（{n} 家）", "{n} independent sources"),
    "single": ("单一来源", "Single source"),
    "discussion": ("仅社区讨论", "Discussion only"),
    "unreviewed": ("未复核", "Not reviewed"),
}
_LEANS = {"left": ("左", "Left"), "center": ("中", "Center"), "right": ("右", "Right")}


def follow_note(story: dict[str, Any]) -> str:
    """Say why a story was moved up, or return an empty string."""
    followed = (story.get("enrichment_stats") or {}).get("followed")
    return f"因为你关注{followed}" if followed else ""


def evidence_labels(story: dict[str, Any]) -> tuple[str, str]:
    """Return the Chinese and English evidence label of a story; empty for older stories.

    With two or more labelled outlets it also says how they lean, e.g. ``左 2 · 右 1``.
    Outlet notes come last, e.g. ``含官方媒体``.
    """
    evidence = (story.get("enrichment_stats") or {}).get("evidence") or {}
    zh, en = _LABELS.get(str(evidence.get("level")), ("", ""))
    count = len(evidence.get("publishers") or [])
    leans = evidence.get("leans") or {}
    zh, en = zh.format(n=count), en.format(n=count)
    if sum(leans.values()) > 1:
        shown = [(names, leans[lean]) for lean, names in _LEANS.items() if leans.get(lean)]
        zh = " · ".join([zh, *(f"{names[0]} {number}" for names, number in shown)])
        en = " · ".join([en, *(f"{names[1]} {number}" for names, number in shown)])
    if zh and (notes := evidence.get("notes")):  # appended after format: a note may contain braces
        zh = f"{zh} · {'含' if count > 1 else ''}{'、'.join(notes)}"
        en = f"{en} · {'incl. ' if count > 1 else ''}{', '.join(notes)}"
    return zh, en


def _publisher(url: Any) -> str:
    """Return the registrable domain of a URL, which stands for its publisher."""
    labels = (urlsplit(str(url or "")).hostname or "").lower().split(".")
    keep = 3 if len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in _SHARED_SUFFIXES else 2
    return ".".join(labels[-keep:])


def _text_of(row: dict[str, Any]) -> str:
    """The original words of an entry; its extracted summary only when those are gone."""
    title = f"{row.get('raw_title') or ''} {row.get('title') or ''}"
    body = str(row.get("raw_text") or "").strip()
    if body:
        return f"{title}\n{body}"
    claims = " ".join(str(claim) for claim in row.get("key_claims") or [])
    return f"{title}\n{row.get('title_zh') or ''}\n{row.get('summary_zh') or ''}\n{claims}"


def independent_publishers(
    entries: Sequence[dict[str, Any]], confirming: Iterable[dict[str, Any]] = ()
) -> list[str]:
    """Return publishers that reported on their own: no reprints, no discussion sites."""
    publishers: list[str] = []
    texts: list[str] = []
    for row in entries:
        publisher, body = _publisher(row.get("url")), str(row.get("raw_text") or "")
        discussion = str(row.get("source_type") or "").lower() in _DISCUSSION_TYPES or publisher in _DISCUSSION_HOSTS
        if not publisher or publisher in publishers or discussion or row.get("reprint_of"):
            continue
        if any(is_reprint(body, other) for other in texts):
            continue
        publishers.append(publisher)
        texts.append(body)
    for row in confirming:
        publisher = _publisher(row.get("url"))
        if publisher and publisher not in publishers and publisher not in _DISCUSSION_HOSTS:
            publishers.append(publisher)
    return publishers


def _count_leans(entries: Sequence[dict[str, Any]], publishers: list[str]) -> dict[str, int]:
    """Count the labelled outlets among the independent publishers, each one once."""
    by_publisher: dict[str, str] = {}
    for row in entries:
        publisher, lean = _publisher(row.get("url")), lean_of(row.get("source_id"))
        if lean and publisher in publishers:
            by_publisher.setdefault(publisher, lean)
    return dict(Counter(by_publisher.values()))


def _outlet_notes(entries: Sequence[dict[str, Any]], publishers: list[str]) -> list[str]:
    """Return the distinct outlet notes among the independent publishers, in source order."""
    by_publisher: dict[str, str] = {}
    for row in entries:
        publisher, note = _publisher(row.get("url")), note_of(row.get("source_id"))
        if note and publisher in publishers:
            by_publisher.setdefault(publisher, note)
    return list(dict.fromkeys(by_publisher.values()))


def _checked_text(text: str, known: list[Quantity]) -> tuple[str, int]:
    """Remove the statements whose numbers no source contains; returns the text and how many were removed."""
    if not unsupported(text, known):
        return text, 0
    kept: list[str] = []
    removed = 0
    for sentence in _SENTENCE_RE.findall(text):
        if unsupported(sentence, known):
            sentence = _ASIDE_RE.sub(lambda aside: "" if unsupported(aside[0], known) else aside[0], sentence)
            removed += 1
            if unsupported(sentence, known):
                continue
        kept.append(sentence)
    remaining = "".join(kept).strip()
    return (remaining, removed) if remaining else (f"{text.strip()}{NUMBER_NOTE}", removed)


def supported_text(text: str, sources: Iterable[str]) -> str:
    """Return a text without the sentences whose numbers the sources do not contain; may be empty."""
    checked, _ = _checked_text(text, source_quantities(sources))
    return "" if checked.endswith(NUMBER_NOTE) else checked


def _checked_visuals(blocks: dict[str, Any], known: list[Quantity]) -> dict[str, Any]:
    """Drop figures and charts that contain numbers from nowhere."""

    def _bad(*parts: Any) -> bool:
        return bool(unsupported(" ".join(str(part or "") for part in parts), known))

    checked = dict(blocks)
    figures = [row for row in blocks.get("key_figures") or [] if not _bad(f"{row.get('num')}{row.get('unit') or ''}")]
    checked["key_figures"] = figures if len(figures) >= 2 else []
    for key in ("deck", "figures_note"):
        if _bad(blocks.get(key)):
            checked[key] = ""
    bar = blocks.get("proportion_bar") or {}
    if _bad(bar.get("title"), bar.get("subtitle")) or any(_bad(row.get("value_text")) for row in bar.get("segments") or []):
        checked["proportion_bar"] = None
    for key, rows_key, text_key, fewest in (
        ("timeline", "items", "text", 3), ("positions", "rows", "summary", 2), ("cascade", "steps", "text", 99)):
        block = blocks.get(key)
        if not block:
            continue
        rows = [row for row in block.get(rows_key) or [] if not _bad(row.get(text_key))]
        if len(rows) != len(block.get(rows_key) or []):
            checked[key] = {**block, rows_key: rows} if len(rows) >= fewest else None
    return checked


def _review(
    story: dict[str, Any], keys: Sequence[str], entries: list[dict[str, Any]],
    web: dict[str, list[dict[str, Any]]], context: Sequence[str], degraded: bool,
) -> None:
    rows = [row for bucket in web.values() for row in bucket if isinstance(row, dict)]
    known = source_quantities([
        *map(_text_of, entries), *(f"{row.get('title') or ''}\n{row.get('content') or ''}" for row in rows), *context])
    removed = 0
    if entries:
        for key in keys:
            story[key], count = _checked_text(str(story.get(key) or ""), known)
            removed += count
        if unsupported(str(story.get("headline") or ""), known):
            titles = [str(row.get("title_zh") or "") for row in entries]
            story["headline"] = next(
                (title[:160] for title in titles if title and not unsupported(title, known)), story["headline"])
            removed += 1
        visuals = story.get("visual_blocks")
        if isinstance(visuals, BaseModel):
            visuals = visuals.model_dump()
        if isinstance(visuals, dict) and visuals:
            story["visual_blocks"] = _checked_visuals(visuals, known)
    stated = [claim for claim in find_quantities(str(story.get(keys[0]) or "")) if claim.checkable]
    confirming = [
        row for row in web.get("facts_web") or []
        if any(is_supported(claim, source_quantities([str(row.get("content") or "")])) for claim in stated)]
    publishers = independent_publishers(entries, confirming)
    level = "multiple" if len(publishers) > 1 else "single" if publishers else "discussion"
    story["enrichment_stats"] = {
        **(story.get("enrichment_stats") or {}),
        "evidence": {
            "level": "unreviewed" if degraded else level, "publishers": publishers[:8], "removed": removed,
            "leans": _count_leans(entries, publishers), "notes": _outlet_notes(entries, publishers)}}
    if followed := followed_label(entries):
        story["enrichment_stats"]["followed"] = followed
    if is_muted(entries):
        story[keys[0]] = first_sentence(story[keys[0]])
    if removed:
        logger.info("Removed %d unsupported number statement(s) from '%s'", removed, str(story.get("headline"))[:40])


async def review_story(
    story: dict[str, Any], *, keys: Sequence[str], entries_by_id: dict[int, dict[str, Any]],
    web: dict[str, list[dict[str, Any]]] | None = None, context: Sequence[str] = (), degraded: bool = False,
) -> None:
    """Remove unsupported numbers from a story in place and record how well it is sourced.

    ``keys`` names the text fields, the facts first. ``degraded`` marks stories that were not written
    by the model but copied from summaries.
    """
    entries = [entries_by_id[entry_id] for entry_id in story.get("entry_ids") or [] if entry_id in entries_by_id]
    await asyncio.to_thread(_review, story, keys, entries, web or {}, context, degraded)
