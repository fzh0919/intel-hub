"""Schemas and deterministic guards for ZH -> EN briefing translations (L4).

Anything that fails a guard is dropped; the renderer then hides that part in the
English view. No accepted value may contain Chinese text.
"""

from __future__ import annotations

import functools
import logging
import re
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

from src.pipeline.html_i18n import contains_cjk, has_zh_magnitude, magnitude_matches

logger = logging.getLogger(__name__)


class _Loose(BaseModel):  # empty defaults: the guards reject one bad item, not the whole call
    model_config = ConfigDict(extra="ignore")


class TranslatedMorningItem(_Loose):
    story_code: str = ""
    headline: str = ""
    brief: str = ""


class TranslatedMorningBatch(_Loose):
    items: list[TranslatedMorningItem]


class TranslatedBriefItem(_Loose):
    story_code: str = ""
    headline: str = ""
    facts_text: str = ""


class TranslatedBriefBatch(_Loose):
    items: list[TranslatedBriefItem]


class TranslatedKeyFigure(_Loose):
    idx: int = -1
    num: str = ""
    unit: str = ""
    label: str = ""


class TranslatedPositionRow(_Loose):
    idx: int = -1
    actor: str = ""
    tag: str = ""
    summary: str = ""


class TranslatedPositions(_Loose):
    title: str = ""
    rows: list[TranslatedPositionRow] = []
    core_gap: str = ""


class TranslatedProportionSeg(_Loose):
    idx: int = -1
    label: str = ""
    value_text: str = ""


class TranslatedProportionBar(_Loose):
    title: str = ""
    subtitle: str = ""
    source: str = ""
    threshold_label: str = ""
    segments: list[TranslatedProportionSeg] = []


class TranslatedTimelineNode(_Loose):
    idx: int = -1
    date: str = ""
    text: str = ""


class TranslatedTimeline(_Loose):
    title: str = ""
    items: list[TranslatedTimelineNode] = []


class TranslatedCascadeStep(_Loose):
    idx: int = -1
    label: str = ""
    text: str = ""


class TranslatedCascade(_Loose):
    title: str = ""
    steps: list[TranslatedCascadeStep] = []


def _text(value: Any) -> str:
    return str(value or "").strip()


_SUB_MODELS: dict[str, type[BaseModel]] = {
    "positions": TranslatedPositions, "proportion_bar": TranslatedProportionBar, "timeline": TranslatedTimeline, "cascade": TranslatedCascade,
}


class TranslatedVisualBlocks(_Loose):
    deck: str = ""
    key_figures: list[TranslatedKeyFigure] = []
    figures_note: str = ""
    positions: TranslatedPositions | None = None
    proportion_bar: TranslatedProportionBar | None = None
    timeline: TranslatedTimeline | None = None
    cascade: TranslatedCascade | None = None

    @model_validator(mode="before")
    @classmethod
    def _degrade_fields(cls, data: Any) -> Any:
        """A malformed sub-block drops only itself, never the story's prose."""
        if not isinstance(data, dict):
            return {}
        out: dict[str, Any] = {key: str(data.get(key) or "") for key in ("deck", "figures_note")}
        models: dict[str, type[BaseModel]] = {**_SUB_MODELS, "key_figures": TranslatedKeyFigure}
        for key, model in models.items():
            raw = data.get(key)
            if raw is None:
                continue
            try:
                out[key] = ([model.model_validate(x) for x in raw] if key == "key_figures"
                            else model.model_validate(raw))
            except (ValidationError, TypeError, ValueError):
                logger.warning("html_translate: malformed visual sub-block %s; no English version", key)
        return out


class TranslatedEveningDossier(_Loose):
    headline: str
    facts_text: str
    perspectives_text: str = ""
    community_text: str = ""
    visual_blocks: TranslatedVisualBlocks | None = None
    photo_caption: str = ""
    photo_credit: str = ""


# --- Deterministic guards -------------------------------------------------------------

def _aligned(source: list[Any], translated: list[Any]) -> list[Any] | None:
    """Reorder ``translated`` by idx, or None unless its idx set is exactly 0..n-1."""
    if sorted(item.idx for item in translated) != list(range(len(source))):
        return None
    return sorted(translated, key=lambda item: item.idx)


# A unit translation must not smuggle in a scale the locked number never had ("100" + "billion USD").
_SCALE_IN_UNIT_RE = re.compile(
    r"(?i:\b(?:hundred|thousand|million|billion|trillion|bn|mn|tn|trn)s?\b)|(?<![A-Za-z])[kKMBT](?![A-Za-z])")


def _english_only(merger: Callable[[Any, Any], Any]) -> Callable[[Any, Any], Any]:
    """Reject a merged sub-block if any of its strings still contains Chinese."""

    def has_cjk(value: Any) -> bool:
        if isinstance(value, dict):
            return any(has_cjk(v) for v in value.values())
        if isinstance(value, list):
            return any(has_cjk(v) for v in value)
        return isinstance(value, str) and contains_cjk(value)

    @functools.wraps(merger)
    def wrapper(source: Any, tr: Any) -> Any:
        merged = merger(source, tr)
        return None if merged is None or has_cjk(merged) else merged

    return wrapper


def _figure_value(src: dict[str, Any], item: TranslatedKeyFigure) -> tuple[str, str] | None:
    """Return the English (num, unit): numbers stay locked, Chinese units come from the model."""
    num, unit = _text(src.get("num")), _text(src.get("unit"))
    en_num, en_unit = _text(item.num), _text(item.unit)
    if has_zh_magnitude(num, unit):
        ok = not contains_cjk(en_num + en_unit) and magnitude_matches(num + unit, f"{en_num} {en_unit}")
        return (en_num, en_unit) if ok else None
    if contains_cjk(num):
        if contains_cjk(en_num) or not magnitude_matches(num, en_num):
            return None
        num = en_num
    if contains_cjk(unit):
        if not en_unit or contains_cjk(en_unit) or _SCALE_IN_UNIT_RE.search(en_unit):
            return None
        if not set(re.findall(r"\d+", en_unit)) <= set(re.findall(r"\d+", unit)):
            return None
        unit = en_unit
    return num, unit


@_english_only
def _merge_figures(source: list[dict[str, Any]], tr: list[TranslatedKeyFigure]) -> list[dict[str, Any]] | None:
    items = _aligned(source, tr)
    if items is None:
        return None
    merged = []
    for src, item in zip(source, items):
        value, label = _figure_value(src, item), _text(item.label)
        if value is None or not label:
            return None
        merged.append({**src, "num": value[0], "unit": value[1], "label": label})
    return merged


@_english_only
def _merge_positions(source: dict[str, Any], tr: TranslatedPositions) -> dict[str, Any] | None:
    rows = _aligned(source.get("rows") or [], tr.rows)
    has_gap = bool(_text(source.get("core_gap")))
    if rows is None or (has_gap and not _text(tr.core_gap)):
        return None
    merged = []
    for src, row in zip(source.get("rows") or [], rows):
        has_tag = bool(_text(src.get("tag")))
        if not _text(row.actor) or not _text(row.summary) or (has_tag and not _text(row.tag)):
            return None
        merged.append({**src, "actor": row.actor, "summary": row.summary,
                       "tag": _text(row.tag) if has_tag else ""})
    return {**source, "title": _text(tr.title), "rows": merged, "core_gap": _text(tr.core_gap) if has_gap else ""}


@_english_only
def _merge_proportion(source: dict[str, Any], tr: TranslatedProportionBar) -> dict[str, Any] | None:
    segments = _aligned(source.get("segments") or [], tr.segments)
    if segments is None or not _text(tr.title):
        return None
    merged = []
    for src, seg in zip(source.get("segments") or [], segments):
        value_text = _text(src.get("value_text"))
        if not _text(seg.label):
            return None
        if contains_cjk(value_text):
            if not magnitude_matches(value_text, seg.value_text):
                return None
            value_text = _text(seg.value_text)
        merged.append({**src, "label": seg.label, "value_text": value_text})
    out = {**source, "title": tr.title, "segments": merged}
    for key in ("subtitle", "source", "threshold_label"):
        out[key] = _text(getattr(tr, key)) if _text(source.get(key)) else ""
        if _text(source.get(key)) and not out[key]:
            return None
    return out


@_english_only
def _merge_timeline(source: dict[str, Any], tr: TranslatedTimeline) -> dict[str, Any] | None:
    nodes = _aligned(source.get("items") or [], tr.items)
    if nodes is None or any(not _text(n.date) or not _text(n.text) for n in nodes):
        return None
    merged = [{**src, "date": node.date, "text": node.text} for src, node in zip(source["items"], nodes)]
    return {**source, "title": _text(tr.title), "items": merged}


@_english_only
def _merge_cascade(source: dict[str, Any], tr: TranslatedCascade) -> dict[str, Any] | None:
    steps = _aligned(source.get("steps") or [], tr.steps)
    if steps is None or any(not _text(s.label) or not _text(s.text) for s in steps):
        return None
    merged = [{**src, "label": step.label, "text": step.text} for src, step in zip(source["steps"], steps)]
    return {**source, "title": _text(tr.title), "steps": merged}


_MERGERS: dict[str, Callable[[Any, Any], Any]] = {
    "positions": _merge_positions, "proportion_bar": _merge_proportion,
    "timeline": _merge_timeline, "cascade": _merge_cascade,
}


def merge_visual_blocks(code: str, source: dict[str, Any], tr: TranslatedVisualBlocks | None) -> dict[str, Any]:
    """Return only the sub-blocks whose translation passed; absent keys are hidden in the English view."""
    tr = tr or TranslatedVisualBlocks()
    out: dict[str, Any] = {}
    if _text(source.get("deck")) and _text(tr.deck):
        if contains_cjk(tr.deck):
            logger.warning("html_translate %s: deck contains Chinese; no English version", code)
        else:
            out["deck"] = _text(tr.deck)
    figures = source.get("key_figures") or []
    if figures:
        merged = _merge_figures(figures, tr.key_figures)
        note = _text(tr.figures_note) if _text(source.get("figures_note")) else ""
        note_ok = bool(note) == bool(_text(source.get("figures_note"))) and not contains_cjk(note)
        if merged is None or not note_ok:
            logger.warning("html_translate %s: key_figures failed idx/number/text checks; no English version", code)
        else:
            out.update(key_figures=merged, figures_note=note)
    for key, merger in _MERGERS.items():
        if not source.get(key):
            continue
        block = getattr(tr, key)
        merged_block = merger(source[key], block) if block is not None else None
        if merged_block is None:
            logger.warning("html_translate %s: %s failed idx/number/text checks; no English version", code, key)
        else:
            out[key] = merged_block
    return out


def invalid_prose(source: dict[str, str], translated: dict[str, Any]) -> list[str]:
    """Fields that are blank despite a non-empty source, or that still contain Chinese."""
    return [key for key, value in source.items()
            if (value and not _text(translated.get(key))) or contains_cjk(_text(translated.get(key)))]
