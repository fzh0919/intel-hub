"""On-demand /ask grounded QA agent with inline citations, Tavily web fusion, #id deep-dive, and fallback (L4)."""

from __future__ import annotations

import html
import logging
import re
from typing import Any

from src.common.schemas import QaAnswerResult, QaCitation, WebCitation
from src.common.time_utils import ms_to_iso_uk, now_utc_ms
from src.engine.rate_limiter import QuotaExceededError, RateLimitCooldownError, RateLimiter
from src.pipeline.briefing_prompts import build_story_deep_ask_prompts
from src.pipeline.digest_synthesizer import format_html_link, split_telegram_html
from src.pipeline.llm_client import LLMClient, SchemaValidationError, TransientLLMError
from src.pipeline.prompts import build_deep_ask_prompts, build_qa_prompts

logger = logging.getLogger(__name__)

_DEEP_ASK_RE = re.compile(r"^#\s*(\d+)(?:\s+(.*))?$", re.DOTALL)
_STORY_ASK_RE = re.compile(r"^#?\s*([EM]\d+)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_INLINE_REF_RE = re.compile(r"\[#(\d+)\]|\[W(\d+)\]")
_CJK_DOMAIN_RE = re.compile(r"([\u4e00-\u9fff：，；、（《【])([A-Za-z0-9-]+\.[A-Za-z]{2,}\b)")
_REALTIME_INTENT_RE = re.compile(
    r"(?:今天|今日|最新|现在|目前|刚刚|股价|价格|汇率|发布了吗|today|latest|now|price)",
    re.IGNORECASE,
)


def _space_bare_domains(text: str) -> str:
    """Insert a space between Chinese text/punctuation and bare domains to prevent Telegram Punycode links."""
    return _CJK_DOMAIN_RE.sub(r"\1 \2", text)


def _format_citation_line(cite: QaCitation) -> str:
    link = format_html_link(cite.title_zh, cite.url)
    pub = html.escape(cite.published_at_uk, quote=True)
    return f"↳ <code>#{cite.intel_id}</code> {link} ({pub})"


def _format_web_citation_line(cite: WebCitation) -> str:
    link = format_html_link(cite.title, cite.url)
    date_part = f" · {html.escape(cite.published_date, quote=True)}" if cite.published_date else ""
    return f"🌐 <code>[W{cite.web_id}]</code> {link} (实时搜索{date_part})"


def _format_web_meta_footer(web_meta: dict[str, Any] | None) -> str:
    if not web_meta or not web_meta.get("enabled"):
        return ""
    status = web_meta.get("status")
    total_used = int(web_meta.get("total_used") or 0)
    total_limit = int(web_meta.get("total_limit") or 0)
    if status == "ok":
        slot_label = html.escape(str(web_meta.get("used_label") or "Key#1"), quote=True)
        keys = web_meta.get("keys") or []
        key_info = next((k for k in keys if k.get("label") == slot_label), None)
        key_part = f"{slot_label} {key_info['used']}/{key_info['limit']}" if key_info else slot_label
        total_part = f" · 合计 {total_used}/{total_limit}" if len(keys) > 1 else ""
        return f"<i>🔍 Tavily 联网 ({key_part}{total_part})</i>"
    if status == "exhausted":
        if total_used <= 0:
            return "<i>⚠️ Tavily 本月额度已在服务端用尽（本地计数 0），本次仅基于本地存档</i>"
        return f"<i>⚠️ Tavily 本月额度已用尽 ({total_used}/{total_limit})，本次仅基于本地存档</i>"
    if status == "invalid_keys":
        return "<i>⚠️ Tavily API Key 无效，本次仅基于本地存档</i>"
    if status == "rate_limited":
        return "<i>⚠️ Tavily 当前限流，稍后重试，本次仅基于本地存档</i>"
    if status == "error":
        return "<i>⚠️ Tavily 实时搜索暂不可用，本次仅基于本地存档</i>"
    return ""


def _format_snippet_fallback(
    question: str,
    candidates: list[dict[str, Any]],
    *,
    reason: str,
    web_results: list[dict[str, Any]] | None = None,
    web_meta: dict[str, Any] | None = None,
) -> str:
    lines = [
        f"<b>[预算/限流保护模式：{html.escape(reason, quote=True)}]</b>",
        f"问题：<i>{html.escape(question[:120], quote=True)}</i>",
        "",
    ]
    if candidates:
        lines.append("以下为本地存档 FTS5 原始匹配条目：")
        for idx, row in enumerate(candidates[:5], start=1):
            title = str(row.get("title_zh") or "Untitled")
            pub = ms_to_iso_uk(int(row["published_at_ms"]))
            stance = html.escape(str(row.get("stance") or "INFO"), quote=True)
            summary = html.escape(str(row.get("summary_zh") or "")[:180], quote=True)
            link = format_html_link(title, row.get("url"))
            iid = row.get("id") or row.get("intel_id")
            tag = f"<code>#{iid}</code> " if iid is not None else ""
            lines.append(f"{idx}. {tag}{link} ({html.escape(pub, quote=True)} · {stance})\n{summary}")
    if web_results:
        lines.append("以下为 Tavily 实时搜索原始摘要：")
        for idx, item in enumerate(web_results[:4], start=1):
            link = format_html_link(str(item.get("title") or "Untitled"), item.get("url"))
            snippet = html.escape(str(item.get("content") or "")[:180], quote=True)
            lines.append(f"{idx}. 🌐 <code>[W{idx}]</code> {link}\n{snippet}")
    footer = _format_web_meta_footer(web_meta)
    if footer:
        lines.append(footer)
    pages = split_telegram_html(lines, max_chars=3800)
    return pages[0] if pages else lines[0]


def _ground_local_citations(
    result: QaAnswerResult, candidates: list[dict[str, Any]] | None
) -> list[QaCitation]:
    """Rebuild local citations from candidate rows and drop ids the model invented."""
    candidate_by_id: dict[int, dict[str, Any]] = {
        int(c["id"]): c for c in (candidates or []) if c.get("id") is not None
    }
    cites: list[QaCitation] = []
    for cite in result.citations[:8]:
        row = candidate_by_id.get(cite.intel_id)
        if candidates is not None and row is None:
            continue
        if row is None:
            cites.append(cite)
            continue
        try:
            published = ms_to_iso_uk(int(row["published_at_ms"]))
        except (KeyError, TypeError, ValueError):
            published = cite.published_at_uk
        cites.append(
            QaCitation(
                intel_id=cite.intel_id,
                title_zh=str(row.get("title_zh") or cite.title_zh),
                published_at_uk=published,
                url=row.get("url"),
            )
        )
    return cites


def _rebuild_web_citations(web_results: list[dict[str, Any]] | None) -> list[WebCitation]:
    """Rebuild web citations straight from raw Tavily results so URLs cannot be fabricated."""
    web_cites: list[WebCitation] = []
    for web_id, item in enumerate((web_results or [])[:5], start=1):
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        published_date = item.get("published_date")
        try:
            web_cites.append(
                WebCitation(
                    web_id=web_id,
                    title=str(item.get("title") or f"Web #{web_id}"),
                    url=url,
                    published_date=str(published_date) if published_date else None,
                )
            )
        except ValueError:
            logger.warning("Skipped non-http Tavily result for web citation #%s", web_id)
    return web_cites


def _render_qa_html(
    result: QaAnswerResult,
    *,
    candidates: list[dict[str, Any]] | None = None,
    web_results: list[dict[str, Any]] | None = None,
    web_meta: dict[str, Any] | None = None,
) -> str:
    escaped = html.escape(_space_bare_domains(result.answer_zh), quote=True)

    cites = _ground_local_citations(result, candidates)
    cite_by_id = {c.intel_id: c for c in cites}
    used_ids: set[int] = set()

    # The model's own web_citations are ignored: web ids always map to Tavily order.
    web_cites = _rebuild_web_citations(web_results)
    web_by_id = {w.web_id: w for w in web_cites}
    used_web_ids: set[int] = set()

    def _replace_ref(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            cid = int(match.group(1))
            cite = cite_by_id.get(cid)
            if cite is None:
                return ""
            used_ids.add(cid)
            return f"\n{_format_citation_line(cite)}"
        wid = int(match.group(2))
        wcite = web_by_id.get(wid)
        if wcite is None:
            return ""
        used_web_ids.add(wid)
        return f"\n{_format_web_citation_line(wcite)}"

    rendered_body = _INLINE_REF_RE.sub(_replace_ref, escaped).strip()

    blocks = [rendered_body]
    rem_archive = [c for c in cites if c.intel_id not in used_ids]
    rem_web = [w for w in web_cites if w.web_id not in used_web_ids]
    if rem_archive or rem_web:
        header = "<b>参考来源：</b>" if not (used_ids or used_web_ids) else "<b>其他参考来源：</b>"
        cite_lines = [
            header,
            *(_format_citation_line(c) for c in rem_archive),
            *(_format_web_citation_line(w) for w in rem_web),
        ]
        blocks.append("\n".join(cite_lines))
    footer = _format_web_meta_footer(web_meta)
    if footer:
        blocks.append(footer)
    return "\n\n".join(blocks)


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


def _with_linked_citations(result: QaAnswerResult, rows: list[dict[str, Any]]) -> QaAnswerResult:
    """Rebuild deterministic local citations from evidence rows when the model omitted them."""
    if result.citations or not rows:
        return result
    cites = [
        QaCitation(intel_id=int(r["id"]), title_zh=str(r.get("title_zh") or f"#{r['id']}"),
                   published_at_uk=ms_to_iso_uk(int(r["published_at_ms"])), url=r.get("url"))
        for r in rows[:6]
    ]
    return QaAnswerResult(answer_zh=result.answer_zh, citations=cites)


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
    web_search: Any | None, web_mode: str, story_code: str, sub_question: str,
) -> tuple[str, bool]:
    """Answer /ask E3|M2 grounded on the story dossier, linked raw texts, and one live follow-up."""
    story = await query_service.get_story_for_deep_ask(story_code)
    if not story:
        code = html.escape(story_code.upper(), quote=True)
        return f"未找到编号 {code} 的早/晚报条目，发送 <code>/digest am|pm</code> 查看可用编号。", False
    linked = story.get("linked_entries") or []
    question = sub_question or "最新进展与关键背景"
    label = f"{story.get('story_code') or story_code.upper()} {question}".strip()
    if not _budget_ok(await rate_limiter.get_quota_snapshot()):
        return _format_snippet_fallback(label, linked, reason="仅展示原始检索结果"), False

    web_results, web_meta = await _fetch_story_web_results(
        web_search=web_search, web_mode=web_mode, story=story, sub_question=sub_question
    )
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
    web_search: Any | None, web_mode: str,
) -> tuple[str, bool] | None:
    """Route /ask E3|M2 story codes and /ask #id entry ids before freeform retrieval."""
    story_match = _STORY_ASK_RE.match(cleaned_q)
    if story_match:
        return await _answer_story_deep_item(
            llm_client=llm_client, query_service=query_service, rate_limiter=rate_limiter,
            web_search=web_search, web_mode=web_mode, story_code=story_match.group(1),
            sub_question=(story_match.group(2) or "").strip(),
        )
    deep_match = _DEEP_ASK_RE.match(cleaned_q)
    if deep_match:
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
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Fetch Tavily results when budget and intent allow; optional dependency never raises."""
    if web_search is None or not budget_ok or not _should_use_web(
        web_search=web_search,
        web_mode=web_mode,
        force_web=force_web,
        question=question,
        candidates=candidates,
    ):
        return [], None
    try:
        return await web_search.search(question)
    except Exception as exc:  # optional dependency must never break /ask
        logger.warning("/ask web search failed, degrading to local archive: %s", type(exc).__name__)
        return [], {"enabled": True, "status": "error"}


async def answer_question(
    *,
    llm_client: LLMClient,
    query_service: Any,
    rate_limiter: RateLimiter,
    question: str,
    top_k: int = 8,
    web_search: Any | None = None,
    web_mode: str = "always",
) -> tuple[str, bool]:
    """Answer /ask or /ask #<id> grounded on local archive + optional Tavily real-time web search."""
    cleaned_q = question.strip()
    if not cleaned_q:
        return "请输入具体问题，例如：<code>/ask 英伟达 Blackwell 良率</code> 或 <code>/ask #42 展开说说评论区</code>", False

    special = await _answer_special_ask(
        cleaned_q, llm_client=llm_client, query_service=query_service,
        rate_limiter=rate_limiter, web_search=web_search, web_mode=web_mode,
    )
    if special is not None:
        return special

    force_web = False
    if cleaned_q.startswith("!"):
        force_web = True
        cleaned_q = cleaned_q[1:].strip()
        if not cleaned_q:
            return "请输入具体问题，例如：<code>/ask ! 英伟达最新消息</code>", False

    candidates = await query_service.retrieve_for_ask(cleaned_q, top_k=top_k)
    snap = await rate_limiter.get_quota_snapshot()
    budget_ok = _budget_ok(snap)
    web_results, web_meta = await _fetch_web_results(
        web_search=web_search,
        web_mode=web_mode,
        force_web=force_web,
        question=cleaned_q,
        candidates=candidates,
        budget_ok=budget_ok,
    )

    if not candidates and not web_results:
        safe_q = html.escape(cleaned_q[:80], quote=True)
        footer = _format_web_meta_footer(web_meta)
        extra = f"\n{footer}" if footer else ""
        return f"存档中未找到与「{safe_q}」相关的记录（可尝试更换英文 Ticker 或更短关键词）。{extra}", False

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
