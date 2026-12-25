"""On-demand /ask grounded QA agent with inline citations, Tavily web fusion, #id deep-dive, and fallback (L4)."""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Callable
from typing import Any

from src.common.schemas import QaAnswerResult
from src.common.story_ref import StoryRef, parse_story_ref
from src.common.time_utils import now_utc_ms
from src.engine.rate_limiter import QuotaExceededError, RateLimitCooldownError, RateLimiter
from src.pipeline.briefing_prompts import build_story_deep_ask_prompts
from src.pipeline.llm_client import LLMClient, SchemaValidationError, TransientLLMError
from src.pipeline.prompts import build_deep_ask_prompts, build_qa_prompts
from src.pipeline.qa_render import (
    _format_snippet_fallback,
    _format_web_meta_footer,
    _render_qa_html,
    _with_linked_citations,
)

logger = logging.getLogger(__name__)

StageCallback = Callable[[str], None]
STAGE_ARCHIVE = "正在查档案"
STAGE_WEB = "正在联网核对"
STAGE_WRITING = "正在写答案"

_DEEP_ASK_RE = re.compile(r"^#\s*(\d+)(?:\s+(.*))?$", re.DOTALL)
_REALTIME_INTENT_RE = re.compile(
    r"(?:今天|今日|最新|现在|目前|刚刚|股价|价格|汇率|发布了吗|today|latest|now|price)",
    re.IGNORECASE,
)


def _should_use_web(
    *,
    web_search: Any | None,
    web_mode: str,
    force_web: bool,
    question: str,
    candidates: list[dict[str, Any]],
) -> bool:
    if web_search is None or not getattr(web_search, "enabled", False) or web_mode == "off":
        return False
    if force_web or web_mode == "always":
        return True
    if len(candidates) < 3:
        return True
    if _REALTIME_INTENT_RE.search(question):
        newest_ms = max(int(c["published_at_ms"]) for c in candidates)
        if (now_utc_ms() - newest_ms) > 12 * 3_600_000:
            return True
    return False


def _budget_ok(snap: dict[str, Any]) -> bool:
    return (
        snap.get("reserved_remaining_requests", 0) >= 2
        and snap.get("reserved_remaining_tokens", 0) >= 4000
        and snap.get("cooldown_remaining_sec", 0) <= 0
    )


async def _answer_deep_item(
    *,
    llm_client: LLMClient,
    query_service: Any,
    rate_limiter: RateLimiter,
    intel_id: int,
    sub_question: str,
) -> tuple[str, bool]:
    entry = await query_service.get_entry_for_deep_ask(intel_id)
    if not entry:
        return f"存档中未找到编号为 <code>#{intel_id}</code> 的记录。", False

    label = sub_question or f"深度分析 #{intel_id}"
    snap = await rate_limiter.get_quota_snapshot()
    if not _budget_ok(snap):
        return _format_snippet_fallback(label, [entry], reason="仅展示原始检索结果"), False

    sys_p, usr_p = build_deep_ask_prompts(entry, sub_question)
    try:
        result = await llm_client.complete_json(
            stage="qa",
            system_prompt=sys_p,
            user_prompt=usr_p,
            schema_cls=QaAnswerResult,
            max_tokens=30720,
        )
        result = _with_linked_citations(result, [entry])
        return _render_qa_html(result, candidates=[entry]), True
    except (QuotaExceededError, RateLimitCooldownError, TransientLLMError, SchemaValidationError) as exc:
        logger.warning("/ask #%s degraded to snippet fallback: %s", intel_id, exc)
        return _format_snippet_fallback(label, [entry], reason="模型暂时不可用，降级为检索摘要"), False


async def _fetch_story_web_results(
    *, web_search: Any | None, web_mode: str, story: dict[str, Any], sub_question: str
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Run exactly one targeted Tavily follow-up for /ask E3|M2; optional dependency never raises."""
    if web_search is None or not getattr(web_search, "enabled", False) or web_mode == "off":
        return [], None
    query = f"{str(story.get('headline') or '').strip()} {sub_question or 'latest updates'}".strip()[:240]
    if not query:
        return [], None
    try:
        return await web_search.search(query, max_results=4, topic="news", days=3)
    except Exception as exc:  # optional dependency must never break /ask
        logger.warning("/ask story web search failed, degrading to local archive: %s", type(exc).__name__)
        return [], {"enabled": True, "status": "error"}


async def _answer_story_deep_item(
    *, llm_client: LLMClient, query_service: Any, rate_limiter: RateLimiter,
    web_search: Any | None, web_mode: str, ref: StoryRef, on_stage: StageCallback,
) -> tuple[str, bool] | None:
    """Answer about one briefing item from its dossier, raw texts and one live search.

    Returns None when an undated code matches nothing and a question follows it: 'M5 续航' is then
    an ordinary question.
    """
    story_code, sub_question = ref.code, ref.question
    story = await query_service.get_story_for_deep_ask(story_code, uk_date=ref.date)
    if not story:
        if ref.date is None and sub_question:
            return None
        when = f"{ref.date} " if ref.date else ""
        return f"未找到编号 {when}{story_code} 的早/晚报条目，发送 /today 查看可用编号。", False
    linked = story.get("linked_entries") or []
    question = sub_question or "最新进展与关键背景"
    label = f"{story.get('story_code') or story_code.upper()} {question}".strip()
    if not _budget_ok(await rate_limiter.get_quota_snapshot()):
        return _format_snippet_fallback(label, linked, reason="仅展示原始检索结果"), False

    on_stage(STAGE_WEB)
    web_results, web_meta = await _fetch_story_web_results(
        web_search=web_search, web_mode=web_mode, story=story, sub_question=sub_question
    )
    on_stage(STAGE_WRITING)
    sys_p, usr_p = build_story_deep_ask_prompts(
        story=story, linked_entries=linked, question=question, web_results=web_results
    )
    try:
        result = await llm_client.complete_json(
            stage="qa", system_prompt=sys_p, user_prompt=usr_p, schema_cls=QaAnswerResult, max_tokens=30720
        )
        result = _with_linked_citations(result, linked)
        return _render_qa_html(result, candidates=linked, web_results=web_results, web_meta=web_meta), True
    except (QuotaExceededError, RateLimitCooldownError, TransientLLMError, SchemaValidationError) as exc:
        logger.warning("/ask story %s degraded to snippet fallback: %s", story_code, exc)
        return _format_snippet_fallback(
            label, linked, reason="模型暂时不可用，降级为检索摘要", web_results=web_results, web_meta=web_meta
        ), False


async def _answer_special_ask(
    cleaned_q: str, *, llm_client: LLMClient, query_service: Any, rate_limiter: RateLimiter,
    web_search: Any | None, web_mode: str, on_stage: StageCallback,
) -> tuple[str, bool] | None:
    """Route briefing items and /ask #id entry ids before freeform retrieval."""
    ref = parse_story_ref(cleaned_q, now_utc_ms())
    if ref is not None:
        return await _answer_story_deep_item(
            llm_client=llm_client, query_service=query_service, rate_limiter=rate_limiter,
            web_search=web_search, web_mode=web_mode, ref=ref, on_stage=on_stage,
        )
    deep_match = _DEEP_ASK_RE.match(cleaned_q)
    if deep_match:
        on_stage(STAGE_WRITING)
        return await _answer_deep_item(
            llm_client=llm_client, query_service=query_service, rate_limiter=rate_limiter,
            intel_id=int(deep_match.group(1)), sub_question=(deep_match.group(2) or "").strip(),
        )
    return None


async def _run_qa_completion(
    *,
    llm_client: LLMClient,
    rate_limiter: RateLimiter,
    question: str,
    candidates: list[dict[str, Any]],
    web_results: list[dict[str, Any]],
    web_meta: dict[str, Any] | None,
    snap: dict[str, Any] | None = None,
    budget_ok: bool | None = None,
) -> tuple[str, bool]:
    if snap is None:
        snap = await rate_limiter.get_quota_snapshot()
    if budget_ok is None:
        budget_ok = _budget_ok(snap)
    if not budget_ok:
        return (
            _format_snippet_fallback(
                question, candidates, reason="仅展示原始检索结果", web_results=web_results, web_meta=web_meta
            ),
            False,
        )

    sys_p, usr_p = build_qa_prompts(question, candidates, web_results=web_results)
    try:
        result = await llm_client.complete_json(
            stage="qa",
            system_prompt=sys_p,
            user_prompt=usr_p,
            schema_cls=QaAnswerResult,
            max_tokens=20480,
        )
        return (
            _render_qa_html(result, candidates=candidates, web_results=web_results, web_meta=web_meta),
            True,
        )
    except (QuotaExceededError, RateLimitCooldownError, TransientLLMError, SchemaValidationError) as exc:
        logger.warning("/ask degraded to snippet fallback: %s", exc)
        return (
            _format_snippet_fallback(
                question,
                candidates,
                reason="模型暂时不可用，降级为检索摘要",
                web_results=web_results,
                web_meta=web_meta,
            ),
            False,
        )


async def _fetch_web_results(
    *,
    web_search: Any | None,
    web_mode: str,
    force_web: bool,
    question: str,
    candidates: list[dict[str, Any]],
    budget_ok: bool,
    on_stage: StageCallback,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Fetch Tavily results when budget and intent allow; optional dependency never raises."""
    if not budget_ok or not _should_use_web(
        web_search=web_search,
        web_mode=web_mode,
        force_web=force_web,
        question=question,
        candidates=candidates,
    ):
        return [], None
    assert web_search is not None
    on_stage(STAGE_WEB)
    try:
        return await web_search.search(question)
    except Exception as exc:  # optional dependency must never break /ask
        logger.warning("/ask web search failed, degrading to local archive: %s", type(exc).__name__)
        return [], {"enabled": True, "status": "error"}


def _nothing_found(question: str, web_meta: dict[str, Any] | None) -> str:
    footer = _format_web_meta_footer(web_meta)
    extra = f"\n{footer}" if footer else ""
    safe_q = html.escape(question[:80], quote=True)
    return f"存档中未找到与「{safe_q}」相关的记录（可尝试更换英文 Ticker 或更短关键词）。{extra}"


async def answer_question(
    *,
    llm_client: LLMClient,
    query_service: Any,
    rate_limiter: RateLimiter,
    question: str,
    top_k: int = 8,
    web_search: Any | None = None,
    web_mode: str = "always",
    on_stage: StageCallback = lambda _stage: None,
) -> tuple[str, bool]:
    """Answer a question, a briefing item or an archive entry from the archive and optional web search."""
    cleaned_q = question.strip()
    if not cleaned_q:
        return "请输入具体问题，例如：<code>/ask 英伟达 Blackwell 良率</code> 或 <code>/ask #42 展开说说评论区</code>", False

    special = await _answer_special_ask(
        cleaned_q, llm_client=llm_client, query_service=query_service,
        rate_limiter=rate_limiter, web_search=web_search, web_mode=web_mode, on_stage=on_stage,
    )
    if special is not None:
        return special

    force_web = False
    if cleaned_q.startswith("!"):
        force_web = True
        cleaned_q = cleaned_q[1:].strip()
        if not cleaned_q:
            return "请输入具体问题，例如：<code>/ask ! 英伟达最新消息</code>", False

    snap = await rate_limiter.get_quota_snapshot()
    budget_ok = _budget_ok(snap)
    on_stage(STAGE_ARCHIVE)
    candidates = await query_service.retrieve_for_ask(cleaned_q, top_k=top_k)
    web_results, web_meta = await _fetch_web_results(
        web_search=web_search,
        web_mode=web_mode,
        force_web=force_web,
        question=cleaned_q,
        candidates=candidates,
        budget_ok=budget_ok,
        on_stage=on_stage,
    )

    if not candidates and not web_results:
        return _nothing_found(cleaned_q, web_meta), False

    on_stage(STAGE_WRITING)
    return await _run_qa_completion(
        llm_client=llm_client,
        rate_limiter=rate_limiter,
        question=cleaned_q,
        candidates=candidates,
        web_results=web_results,
        web_meta=web_meta,
        snap=snap,
        budget_ok=budget_ok,
    )
