"""Render /ask answers and their sources as Telegram HTML (L4)."""

from __future__ import annotations

import html
import logging
import re
from typing import Any

from src.common.schemas import QaAnswerResult, QaCitation, WebCitation
from src.common.time_utils import ms_to_iso_uk
from src.pipeline.digest_synthesizer import format_html_link, split_telegram_html

logger = logging.getLogger(__name__)

_INLINE_REF_RE = re.compile(r"\[#(\d+)\]|\[W(\d+)\]")
_UNKNOWN_SOURCE = "（出处无法核对）"
_CJK_DOMAIN_RE = re.compile(r"([\u4e00-\u9fff：，；、（《【])([A-Za-z0-9-]+\.[A-Za-z]{2,}\b)")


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


def _citation_of(row: dict[str, Any]) -> QaCitation:
    return QaCitation(
        intel_id=int(row["id"]), title_zh=str(row.get("title_zh") or f"#{row['id']}"),
        published_at_uk=ms_to_iso_uk(int(row["published_at_ms"])), url=row.get("url"))


def _local_citations(result: QaAnswerResult, candidates: list[dict[str, Any]]) -> tuple[dict[int, QaCitation], list[int]]:
    """Return citations for all evidence rows, and which of them the model listed.

    Titles, dates and links come from the archive, never from the model.
    """
    known = {int(row["id"]): _citation_of(row) for row in candidates if row.get("id") is not None}
    return known, [cite.intel_id for cite in result.citations[:8] if cite.intel_id in known]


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
    candidates: list[dict[str, Any]],
    web_results: list[dict[str, Any]] | None = None,
    web_meta: dict[str, Any] | None = None,
) -> str:
    escaped = html.escape(_space_bare_domains(result.answer_zh), quote=True)

    cite_by_id, listed_ids = _local_citations(result, candidates)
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
                return _UNKNOWN_SOURCE
            used_ids.add(cid)
            return f"\n{_format_citation_line(cite)}"
        wid = int(match.group(2))
        wcite = web_by_id.get(wid)
        if wcite is None:
            return _UNKNOWN_SOURCE
        used_web_ids.add(wid)
        return f"\n{_format_web_citation_line(wcite)}"

    rendered_body = _INLINE_REF_RE.sub(_replace_ref, escaped).strip()

    blocks = [rendered_body]
    if not result.enough_evidence:
        blocks.insert(0, "<b>证据不足，以下结论仅供参考</b>")
        if result.missing_zh.strip():
            blocks.append(f"<b>没查到：</b>{html.escape(result.missing_zh.strip(), quote=True)}")
    if not (used_ids or used_web_ids or listed_ids):
        blocks.append("<i>这个回答没有标明出处，下面的条目只是检索结果。</i>" if web_cites else "<i>这个回答没有标明出处。</i>")
    rem_archive = [cite_by_id[cid] for cid in dict.fromkeys(listed_ids) if cid not in used_ids]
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


def _with_linked_citations(result: QaAnswerResult, rows: list[dict[str, Any]]) -> QaAnswerResult:
    """List the evidence rows as citations when the model omitted them."""
    if result.citations or not rows:
        return result
    return result.model_copy(update={"citations": [_citation_of(row) for row in rows[:6]]})
