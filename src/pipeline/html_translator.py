"""Post-synthesis ZH -> EN translation for offline HTML briefings (L4).

Fail-open by design: a failed, timed-out or incomplete translation is logged and
omitted, so the renderer keeps that story (or visual sub-block) Chinese-only and
hides it in the English view.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel

from src.common.text_norm import wrap_untrusted
from src.pipeline.html_i18n import contains_cjk, sanitize_caption_en
from src.pipeline.html_renderer import _EMPTY_COMMUNITY, _blocks, clean_ai_opener
from src.pipeline.html_translate_guards import (
    TranslatedBriefBatch, TranslatedEveningDossier, TranslatedMorningBatch, TranslatedVisualBlocks,
    _text, invalid_prose, merge_visual_blocks,
)
from src.pipeline.prompts import _system_guard

__all__ = [
    "TranslatedEveningDossier", "TranslatedMorningBatch", "TranslatedVisualBlocks", "merge_visual_blocks",
    "build_prompts", "translate_evening_stories", "translate_morning_sections", "translation_timeout",
]

logger = logging.getLogger(__name__)

_STAGE = "html_translate"
_MAX_TIMEOUT_SEC, _MIN_TIMEOUT_SEC = 240.0, 10.0
_MIN_CONCURRENCY = 4  # worker model, no shared cooldown: fewer waves inside the deadline
_RESERVE_SEC = 45.0  # HTML render + archive write + DB commit
_DEEP_MAX_TOKENS, _BATCH_MAX_TOKENS = 10240, 6144


# --- Prompts and payloads -------------------------------------------------------------

_STYLE = (
    "Translate the Chinese news briefing JSON into concise, idiomatic English journalism "
    "(Economist / FT / Reuters wire register, no translationese). Preserve exact numbers, dates, entity names "
    "and attribution such as 'according to X' or 'officials said'. Do not add or drop facts. Keep paragraph "
    "breaks (\\n\\n) exactly as in the source. Every non-empty input text field needs a non-empty translation. "
    "Copy every story_code and idx unchanged and return every list item exactly once. Convert Chinese "
    "magnitudes exactly (12亿 = 1.2 billion, 3000万 = 30 million). The output must contain no Chinese characters "
    "or Chinese punctuation: romanise names that have no English form, and translate units and outlet names. "
    "For key_figures keep the number as it is and translate only a Chinese unit (个基点 = bps, 美元 = USD)."
)


def build_prompts(payload: Any, schema_cls: type[BaseModel]) -> tuple[str, str]:
    wrapped, nonce = wrap_untrusted(json.dumps(payload, ensure_ascii=False, indent=1))
    schema = json.dumps(schema_cls.model_json_schema(), ensure_ascii=False)
    return _system_guard(nonce, schema, include_time=False), f"{_STYLE}\n\n{wrapped}"


def _code_of(story: dict[str, Any]) -> str:
    return _text(story.get("story_code")).upper()


def _prose_fields(story: dict[str, Any]) -> dict[str, str]:
    fields = {key: _text(story.get(key)) for key in ("headline", "facts_text", "perspectives_text")}
    community = clean_ai_opener(_text(story.get("community_text")))
    renders = len(community) >= 12 and not any(s in community for s in _EMPTY_COMMUNITY)
    fields["community_text"] = community if renders else ""
    return {key: value for key, value in fields.items() if value}


def _visual_payload(blocks: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {key: blocks[key] for key in ("deck", "figures_note") if _text(blocks.get(key))}
    if blocks.get("key_figures"):
        out["key_figures"] = [{"idx": i, **{k: _text(f.get(k)) for k in ("num", "unit", "label")}}
                              for i, f in enumerate(blocks["key_figures"])]
    shapes = {
        "positions": (("title", "core_gap"), "rows", ("actor", "tag", "summary")),
        "proportion_bar": (("title", "subtitle", "source", "threshold_label"), "segments", ("label", "value_text")),
        "timeline": (("title",), "items", ("date", "text")),
        "cascade": (("title",), "steps", ("label", "text")),
    }
    for key, (heads, list_key, item_keys) in shapes.items():
        block = blocks.get(key)
        if block:
            out[key] = {h: _text(block.get(h)) for h in heads}
            out[key][list_key] = [{"idx": i, **{k: _text(x.get(k)) for k in item_keys}}
                                  for i, x in enumerate(block.get(list_key) or [])]
    return out


# --- Calls ----------------------------------------------------------------------------

def translation_timeout(phase_deadline_mono: float | None, mono_fn: Callable[[], float]) -> float:
    if phase_deadline_mono is None:
        return _MAX_TIMEOUT_SEC
    return min(_MAX_TIMEOUT_SEC, max(0.0, phase_deadline_mono - mono_fn() - _RESERVE_SEC))


async def _run_jobs(
    jobs: list[tuple[str, Callable[[], Awaitable[None]]]], concurrency: int, timeout: float,
) -> None:
    """Run jobs under one deadline; each job stores its own result, so finished work survives a timeout."""
    semaphore = asyncio.Semaphore(max(1, int(concurrency)))

    async def one(name: str, job: Callable[[], Awaitable[None]]) -> None:
        async with semaphore:
            try:
                await job()
            except Exception as exc:  # fail-open: one failed translation renders in Chinese
                logger.warning("html_translate %s failed (%s): %s", name, type(exc).__name__, str(exc)[:200])

    try:
        await asyncio.wait_for(asyncio.gather(*(one(name, job) for name, job in jobs)), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning("html_translate timed out after %.1fs; unfinished stories stay Chinese-only", timeout)


def _budget(phase_deadline_mono: float | None, mono_fn: Callable[[], float]) -> float | None:
    timeout = translation_timeout(phase_deadline_mono, mono_fn)
    if timeout < _MIN_TIMEOUT_SEC:
        logger.warning("html_translate skipped: only %.1fs left in the synthesis phase budget", timeout)
        return None
    return timeout


def _batch_job(
    llm_client: Any, stories: list[dict[str, Any]], body_key: str,
    schema_cls: type[BaseModel], out: dict[str, dict[str, Any]],
) -> Callable[[], Awaitable[None]]:
    """One call translating headline + ``body_key`` for every story of a topic."""
    sources = {
        _code_of(s): {key: _text(s.get(key)) for key in ("headline", body_key)}
        for s in stories if _code_of(s)
    }

    async def job() -> None:
        payload = {"items": [{"story_code": code, **fields} for code, fields in sources.items()]}
        system, user = build_prompts(payload, schema_cls)
        result = await llm_client.complete_json(
            stage=_STAGE, system_prompt=system, user_prompt=user,
            schema_cls=schema_cls, max_tokens=_BATCH_MAX_TOKENS)
        returned = {_text(item.story_code).upper(): item.model_dump() for item in result.items}
        for code, fields in sources.items():
            item = returned.get(code)
            bad = list(fields) if item is None else invalid_prose(fields, item)
            if item is None or bad:
                logger.warning("html_translate %s: blank or Chinese %s; story not translated", code, ", ".join(bad))
                continue
            out[code] = {key: _text(item[key]) for key in fields}

    return job


def _keep_photo_text(
    code: str, result: TranslatedEveningDossier, caption_zh: str, credit_zh: str,
    story_out: dict[str, Any], captions: dict[str, str],
) -> None:
    caption = sanitize_caption_en(result.photo_caption, is_file_photo=caption_zh.startswith("资料图"))
    if caption_zh and caption and not contains_cjk(caption):
        captions[code] = caption
    elif caption_zh:
        logger.warning("html_translate %s: photo_caption blank or Chinese; no English caption", code)
    credit = sanitize_caption_en(result.photo_credit, is_file_photo=False)
    if contains_cjk(credit_zh) and credit and not contains_cjk(credit):
        story_out["photo_credit"] = credit


def _deep_job(
    llm_client: Any, story: dict[str, Any], photo: dict[str, Any] | None,
    out: dict[str, dict[str, Any]], captions: dict[str, str],
) -> Callable[[], Awaitable[None]]:
    code, fields, blocks = _code_of(story), _prose_fields(story), _blocks(story)
    caption_zh = _text((photo or {}).get("caption"))
    credit_zh = _text((photo or {}).get("credit"))

    async def job() -> None:
        payload: dict[str, Any] = dict(fields)
        if visual := _visual_payload(blocks):
            payload["visual_blocks"] = visual
        if caption_zh:
            payload["photo_caption"] = caption_zh
        if contains_cjk(credit_zh):
            payload["photo_credit"] = credit_zh
        system, user = build_prompts(payload, TranslatedEveningDossier)
        result = await llm_client.complete_json(
            stage=_STAGE, system_prompt=system, user_prompt=user,
            schema_cls=TranslatedEveningDossier, max_tokens=_DEEP_MAX_TOKENS)
        if bad := invalid_prose(fields, result.model_dump()):
            logger.warning("html_translate %s: blank or Chinese %s; story not translated", code, ", ".join(bad))
            return
        out[code] = {key: _text(getattr(result, key)) for key in fields}
        out[code]["visual_blocks"] = merge_visual_blocks(code, blocks, result.visual_blocks)
        _keep_photo_text(code, result, caption_zh, credit_zh, out[code], captions)

    return job


async def translate_morning_sections(
    *, llm_client: Any, sections: list[dict[str, Any]], concurrency: int = 3,
    phase_deadline_mono: float | None = None, mono_fn: Callable[[], float] = time.monotonic,
) -> dict[str, dict[str, Any]]:
    """Translate morning items, one call per topic. Returns ``{"M1": {...}}`` for successes only."""
    timeout = _budget(phase_deadline_mono, mono_fn)
    if timeout is None:
        return {}
    out: dict[str, dict[str, Any]] = {}
    jobs = [
        (f"morning/{section.get('topic')}",
         _batch_job(llm_client, section["items"], "brief", TranslatedMorningBatch, out))
        for section in sections if section.get("items")
    ]
    await _run_jobs(jobs, max(int(concurrency), _MIN_CONCURRENCY), timeout)
    return dict(out)


async def translate_evening_stories(
    *, llm_client: Any, stories: list[dict[str, Any]],
    photos_by_code: dict[str, dict[str, Any]] | None = None, concurrency: int = 3,
    phase_deadline_mono: float | None = None, mono_fn: Callable[[], float] = time.monotonic,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Translate deep stories one by one and briefs per topic. Returns (by_code, photo_captions_en)."""
    timeout = _budget(phase_deadline_mono, mono_fn)
    if timeout is None:
        return {}, {}
    out: dict[str, dict[str, Any]] = {}
    captions: dict[str, str] = {}
    jobs: list[tuple[str, Callable[[], Awaitable[None]]]] = []
    briefs: dict[str, list[dict[str, Any]]] = {}
    for story in stories:
        if str(story.get("tier") or "deep") == "brief":
            briefs.setdefault(str(story.get("topic")), []).append(story)
        elif code := _code_of(story):
            jobs.append((code, _deep_job(llm_client, story, (photos_by_code or {}).get(code), out, captions)))
    for topic, rows in briefs.items():
        jobs.append((f"briefs/{topic}", _batch_job(llm_client, rows, "facts_text", TranslatedBriefBatch, out)))
    await _run_jobs(jobs, max(int(concurrency), _MIN_CONCURRENCY), timeout)
    return dict(out), dict(captions)
