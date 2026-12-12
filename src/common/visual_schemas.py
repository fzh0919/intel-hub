"""Pydantic v2 visual block models for evening HTML briefings (L0).

Every sub-block degrades independently: malformed LLM output drops only the
offending block (``None`` / ``[]``) and never fails the whole story dossier.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

logger = logging.getLogger(__name__)

_DIGIT_RE = re.compile(r"[0-9]")
_MAX_KEY_FIGURES = 3
_DIRECTIONS = {"up", "down", "neutral"}


def _clean_items(raw: Any, model: type[BaseModel]) -> list[Any]:
    """Parse each list item independently, dropping the ones that fail."""
    out: list[Any] = []
    for item in raw if isinstance(raw, list) else []:
        try:
            out.append(model.model_validate(item))
        except (ValidationError, TypeError, ValueError):
            logger.debug("Dropped malformed %s item", model.__name__)
            continue
    return out


def _norm_str(raw: Any, default: str = "") -> str:
    """Normalize None or string to stripped string (or default)."""
    if raw is None:
        return default
    if isinstance(raw, str):
        return raw.strip()
    return str(raw).strip()


def _safe_text(raw: Any, limit: int) -> str:
    """Only accept real strings; anything else degrades to an empty string."""
    return raw[:limit] if isinstance(raw, str) else ""


def _safe_block(raw: Any, model: type[BaseModel]) -> Any:
    """Parse an optional sub-block, degrading any error to ``None``."""
    if raw is None:
        return None
    try:
        return model.model_validate(raw)
    except (ValidationError, TypeError, ValueError):
        logger.debug("Dropped malformed visual block %s", model.__name__)
        return None


class KeyFigureItem(BaseModel):
    """One hairline key-figure strip cell."""

    model_config = ConfigDict(extra="ignore")

    num: str = Field(..., min_length=1, max_length=20)
    unit: str = Field(default="", max_length=16)
    label: str = Field(..., min_length=1, max_length=60)
    direction: Literal["up", "down", "neutral"] = "neutral"

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        num = _norm_str(data.get("num"))
        if not _DIGIT_RE.search(num):
            raise ValueError("key figure num must contain an ASCII digit")
        direction = data.get("direction")
        return {
            **data,
            "num": num,
            "unit": _norm_str(data.get("unit")),
            "label": _norm_str(data.get("label")),
            "direction": direction if direction in _DIRECTIONS else "neutral",
        }


class PositionRow(BaseModel):
    """One actor stance row inside a positions block."""

    model_config = ConfigDict(extra="ignore")

    actor: str = Field(..., min_length=1, max_length=40)
    tag: str = Field(default="", max_length=20)
    summary: str = Field(..., min_length=1, max_length=240)

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        return {
            **data,
            "actor": _norm_str(data.get("actor")),
            "tag": _norm_str(data.get("tag")),
            "summary": _norm_str(data.get("summary")),
        }


class PositionsBlock(BaseModel):
    """Two-to-four actor positions with an optional core-difference row."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(default="各方立场", max_length=60)
    rows: list[PositionRow] = Field(..., min_length=2, max_length=4)
    core_gap: str = Field(default="", max_length=220)

    @model_validator(mode="before")
    @classmethod
    def _sanitize_rows(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        rows = _clean_items(data.get("rows"), PositionRow)[:4]
        if len(rows) < 2:
            raise ValueError("positions rows must contain 2..4 valid rows")
        return {
            **data,
            "title": _norm_str(data.get("title"), "各方立场") or "各方立场",
            "rows": rows,
            "core_gap": _norm_str(data.get("core_gap")),
        }


class TimelineNode(BaseModel):
    """One chronological node inside a timeline block."""

    model_config = ConfigDict(extra="ignore")

    date: str = Field(..., min_length=1, max_length=32)
    text: str = Field(..., min_length=1, max_length=220)
    upcoming: bool = False

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        return {**data, "date": _norm_str(data.get("date")), "text": _norm_str(data.get("text"))}


class TimelineBlock(BaseModel):
    """Three-to-six chronological turns."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(default="事件脉络", max_length=60)
    items: list[TimelineNode] = Field(..., min_length=3, max_length=6)

    @model_validator(mode="before")
    @classmethod
    def _sanitize_items(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        items = _clean_items(data.get("items"), TimelineNode)[:6]
        if len(items) < 3:
            raise ValueError("timeline items must contain 3..6 valid nodes")
        return {**data, "title": _norm_str(data.get("title"), "事件脉络") or "事件脉络", "items": items}


class CascadeStep(BaseModel):
    """One numbered causal/transmission step."""

    model_config = ConfigDict(extra="ignore")

    label: str = Field(..., min_length=1, max_length=30)
    text: str = Field(..., min_length=1, max_length=220)
    inferred: bool = False

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        return {**data, "label": _norm_str(data.get("label")), "text": _norm_str(data.get("text"))}


class CascadeBlock(BaseModel):
    """Two-to-four causal transmission steps."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(default="传导路径", max_length=60)
    steps: list[CascadeStep] = Field(..., min_length=2, max_length=4)

    @model_validator(mode="before")
    @classmethod
    def _sanitize_steps(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        steps = _clean_items(data.get("steps"), CascadeStep)[:4]
        if len(steps) < 2:
            raise ValueError("cascade steps must contain 2..4 valid steps")
        return {**data, "title": _norm_str(data.get("title"), "传导路径") or "传导路径", "steps": steps}


class ProportionSegment(BaseModel):
    """One monochrome proportion-bar segment."""

    model_config = ConfigDict(extra="ignore")

    label: str = Field(..., min_length=1, max_length=32)
    value_text: str = Field(..., min_length=1, max_length=24)
    value: float = Field(..., gt=0, allow_inf_nan=False)
    style: Literal["solid", "hatch", "muted"] = "solid"

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        style = data.get("style")
        return {
            **data,
            "label": _norm_str(data.get("label")),
            "value_text": _norm_str(data.get("value_text")),
            "style": style if style in {"solid", "hatch", "muted"} else "solid",
        }


class ProportionBarBlock(BaseModel):
    """A single proportion bar with optional threshold marker."""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(..., min_length=1, max_length=80)
    subtitle: str = Field(default="", max_length=100)
    source: str = Field(default="", max_length=120)
    threshold_pct: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    threshold_label: str = Field(default="", max_length=24)
    segments: list[ProportionSegment] = Field(..., min_length=2, max_length=4)

    @model_validator(mode="before")
    @classmethod
    def _sanitize_segments(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        segments = _clean_items(data.get("segments"), ProportionSegment)
        if not 2 <= len(segments) <= 4:
            raise ValueError("proportion segments must contain 2..4 valid segments")
        return {
            **data,
            "title": _norm_str(data.get("title")),
            "subtitle": _norm_str(data.get("subtitle")),
            "source": _norm_str(data.get("source")),
            "threshold_label": _norm_str(data.get("threshold_label")),
            "segments": segments,
        }


class EveningVisualBlocks(BaseModel):
    """Optional structured visual payload attached to an evening story dossier."""

    model_config = ConfigDict(extra="ignore")

    deck: str = Field(default="", max_length=160)
    key_figures: list[KeyFigureItem] = Field(default_factory=list, max_length=_MAX_KEY_FIGURES)
    figures_note: str = Field(default="", max_length=140)
    positions: PositionsBlock | None = None
    timeline: TimelineBlock | None = None
    cascade: CascadeBlock | None = None
    proportion_bar: ProportionBarBlock | None = None

    @model_validator(mode="before")
    @classmethod
    def _degrade_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return {}
        figures = _clean_items(data.get("key_figures"), KeyFigureItem)[:_MAX_KEY_FIGURES]
        return {
            "deck": _safe_text(data.get("deck"), 160),
            "key_figures": figures if len(figures) >= 2 else [],
            "figures_note": _safe_text(data.get("figures_note"), 140),
            "positions": _safe_block(data.get("positions"), PositionsBlock),
            "timeline": _safe_block(data.get("timeline"), TimelineBlock),
            "cascade": _safe_block(data.get("cascade"), CascadeBlock),
            "proportion_bar": _safe_block(data.get("proportion_bar"), ProportionBarBlock),
        }
