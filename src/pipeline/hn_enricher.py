"""Hacker News Algolia story-comment evidence for evening enrichment (L4)."""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import urlencode

import httpx

from src.collectors.base import FetchError
from src.collectors.http_safe import build_safe_http_client, safe_get_with_redirects
from src.collectors.reddit_hn import CommentNode, _filter_valid_comments, _parse_hn_children
from src.common.text_norm import scrub_untrusted_tags
from src.common.time_utils import ms_to_utc_date, now_utc_ms

logger = logging.getLogger(__name__)

_SEARCH_URL = "https://hn.algolia.com/api/v1/search"
_ITEM_URL = "https://hn.algolia.com/api/v1/items/{object_id}"
_JSON_MIMES = frozenset({"application/json", "text/javascript"})
_QUERY_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'_.\-]+")
_MAX_QUERY_CHARS = 200
_MAX_QUERY_TOKENS = 10
_MAX_COMMENT_CHARS = 400
_MAX_CONTENT_CHARS = 1200


def _clean_query(query: str) -> str:
    """Reduce an arbitrary story query to plain ASCII keywords."""
    tokens = _QUERY_TOKEN_RE.findall(query or "")
    return " ".join(tokens[:_MAX_QUERY_TOKENS])[:_MAX_QUERY_CHARS].strip()


def _cutoff_seconds(now_ms: int, days: int) -> int:
    window_ms = max(1, int(days)) * 86_400_000
    return max(0, (int(now_ms) - window_ms) // 1000)


async def _load_json(client: httpx.AsyncClient, url: str) -> dict[str, Any] | None:
    """Fetch a JSON document via the shared SSRF-safe GET; log and return None on failure."""
    try:
        _, _, _, body, _ = await safe_get_with_redirects(
            client, url, allowed_mimes=_JSON_MIMES
        )
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except (httpx.HTTPError, FetchError, ValueError) as exc:
        logger.warning("HN Algolia fetch failed at %s: %s", url, type(exc).__name__)
        return None
    return payload if isinstance(payload, dict) else None


def _format_comment_block(node: CommentNode, index: int) -> str:
    score_part = f" | score={node.score}" if node.score is not None else ""
    body = " ".join(node.body.split())
    if len(body) > _MAX_COMMENT_CHARS:
        cut = body[:_MAX_COMMENT_CHARS].rsplit(" ", 1)[0].rstrip()
        body = f"{cut or body[:_MAX_COMMENT_CHARS].rstrip()}..."
    return f"[HN comment {index} | {node.author}{score_part}] {body}"


def _format_comments(nodes: list[CommentNode], max_comments: int) -> str:
    """Join up to max_comments substantive comments while respecting the content cap."""
    blocks: list[str] = []
    used = 0
    for index, node in enumerate(_filter_valid_comments(nodes)[:max(1, int(max_comments))], start=1):
        block = _format_comment_block(node, index)
        if used + len(block) + 1 > _MAX_CONTENT_CHARS:
            break
        blocks.append(block)
        used += len(block) + 1
    return "\n".join(blocks)


async def _search_hn_story_comments(
    query: str,
    client: httpx.AsyncClient,
    *,
    days: int,
    min_comments: int,
    max_comments: int,
    now_ms: int,
) -> list[dict[str, Any]]:
    params = {
        "query": query,
        "tags": "story",
        "numericFilters": (
            f"created_at_i>{_cutoff_seconds(now_ms, days)},"
            f"num_comments>={max(0, int(min_comments))}"
        ),
        "hitsPerPage": 3,
    }
    search_payload = await _load_json(client, f"{_SEARCH_URL}?{urlencode(params)}")
    hits = list((search_payload or {}).get("hits") or [])
    hit = next(
        (row for row in hits if isinstance(row, dict) and str(row.get("objectID") or "").strip()),
        None,
    )
    if hit is None:
        return []
    object_id = str(hit["objectID"]).strip()
    item_payload = await _load_json(client, _ITEM_URL.format(object_id=object_id))
    if item_payload is None:
        return []
    content = _format_comments(
        _parse_hn_children(list(item_payload.get("children") or [])), max_comments
    )
    if not content:
        return []

    created_ms = int(float(hit.get("created_at_i") or 0) * 1000)
    title = scrub_untrusted_tags(str(hit.get("title") or object_id).strip())[:200]
    return [
        {
            "title": f"HN ({int(hit.get('points') or 0)} pts, "
            f"{int(hit.get('num_comments') or 0)} comments): {title}"[:200],
            "url": f"https://news.ycombinator.com/item?id={object_id}",
            "content": scrub_untrusted_tags(content)[:_MAX_CONTENT_CHARS],
            "published_date": ms_to_utc_date(created_ms) if created_ms else None,
            "score": 1.0,
            "source": "hn_algolia",
        }
    ]


async def search_hn_story_comments(
    query: str,
    *,
    client: httpx.AsyncClient | None = None,
    days: int = 7,
    min_comments: int = 5,
    max_comments: int = 4,
    now_ms: int | None = None,
) -> list[dict[str, Any]]:
    """Return 0-1 Tavily-compatible evidence dicts from matching HN stories and comments."""
    cleaned = _clean_query(query)
    if not cleaned:
        return []
    kwargs = {
        "days": days,
        "min_comments": min_comments,
        "max_comments": max_comments,
        "now_ms": now_ms if now_ms is not None else now_utc_ms(),
    }
    if client is not None:
        return await _search_hn_story_comments(cleaned, client, **kwargs)
    async with build_safe_http_client(timeout_sec=8.0) as local_client:
        return await _search_hn_story_comments(cleaned, local_client, **kwargs)
