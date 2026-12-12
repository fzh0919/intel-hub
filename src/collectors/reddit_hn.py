"""Reddit JSON and Hacker News Algolia thread + top-comment collectors (L2)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from src.common.schemas import TOPIC_FALLBACK, VALID_TOPICS, CollectedItem, TopicType
from src.common.time_utils import now_utc_ms
from src.common.url_norm import hash_canonical_url
from src.config import SourceConfig
from src.version import USER_AGENT
from src.collectors.base import BaseCollector, CollectorRateLimitError, FetchError
from src.collectors.url_fetcher import build_safe_http_client, html_to_clean_text, safe_get_with_redirects

logger = logging.getLogger(__name__)

MAX_THREAD_CHARS = 40_000
MAX_OP_CHARS = 12_000
MAX_TOP_COMMENTS = 18
MAX_REPLIES_PER_TOP = 2
MAX_SINGLE_COMMENT_CHARS = 1_800
_IGNORED_AUTHORS = frozenset({"automoderator", "[deleted]"})
_IGNORED_BODIES = frozenset({"[deleted]", "[removed]"})


def _topic_or_default(topic: str) -> TopicType:
    return topic if topic in VALID_TOPICS else TOPIC_FALLBACK  # type: ignore[return-value]


@dataclass(slots=True)
class CommentNode:
    """Normalized forum comment with optional score and nested replies."""

    author: str
    body: str
    score: int | None = None
    replies: list[CommentNode] = field(default_factory=list)


def passes_maturity_gate(
    source: SourceConfig,
    *,
    created_at_ms: int,
    now_ms: int,
    num_comments: int,
    score: int,
) -> bool:
    """Delay ingesting brand-new threads until debate settles (or 4h fallback)."""
    age_minutes = max(0.0, (now_ms - created_at_ms) / 60_000.0)
    if age_minutes >= 240.0:
        return True
    if age_minutes < float(source.min_age_minutes):
        return False
    return num_comments >= source.min_comments or score >= source.min_score


def _trim_word_boundary(text: str, max_chars: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[:max_chars].rsplit(" ", 1)[0].rstrip()
    return (cut if len(cut) >= max_chars // 2 else cleaned[:max_chars].rstrip()) + "..."


def _filter_valid_comments(nodes: list[CommentNode]) -> list[CommentNode]:
    valid: list[CommentNode] = []
    for node in nodes:
        author_l = node.author.strip().lower()
        body_clean = " ".join(node.body.split())
        if author_l in _IGNORED_AUTHORS or body_clean.lower() in _IGNORED_BODIES:
            continue
        if len(body_clean) < 20:
            continue
        valid.append(
            CommentNode(
                author=node.author.strip() or "anon",
                body=body_clean,
                score=node.score,
                replies=_filter_valid_comments(node.replies),
            )
        )
    if any(c.score is not None for c in valid):
        valid.sort(key=lambda c: c.score if c.score is not None else -10**9, reverse=True)
    return valid


def _format_comment_line(prefix: str, node: CommentNode) -> str:
    score_part = f" | score={node.score}" if node.score is not None else ""
    body = _trim_word_boundary(node.body, MAX_SINGLE_COMMENT_CHARS)
    return f"{prefix} | {node.author}{score_part}] {body}"


def serialize_thread(
    *,
    source_label: str,
    title: str,
    score: int,
    num_comments: int,
    external_url: str | None,
    discussion_url: str,
    op_text: str,
    comments: list[CommentNode],
) -> str:
    """Deterministically serialize post + top comments within MAX_THREAD_CHARS."""
    lines = [f"[POST | {source_label} | score={score} | comments={num_comments}]", f"Title: {title}"]
    if external_url and external_url != discussion_url:
        lines.append(f"Link: {external_url}")
    if op_text.strip():
        lines.append(f"[OP]\n{_trim_word_boundary(op_text, MAX_OP_CHARS)}")

    base = "\n".join(lines)
    ranked = _filter_valid_comments(comments)[:MAX_TOP_COMMENTS]
    if not ranked:
        return base[:MAX_THREAD_CHARS]

    comment_blocks: list[str] = ["[TOP COMMENTS]"]
    used_len = len(base) + len("\n[TOP COMMENTS]") + 2

    for idx, top in enumerate(ranked, start=1):
        block_lines = [_format_comment_line(f"[C#{idx}", top)]
        for reply in top.replies[:MAX_REPLIES_PER_TOP]:
            block_lines.append(_format_comment_line("  > [Reply", reply))
        block = "\n".join(block_lines)
        if used_len + len(block) + 1 > MAX_THREAD_CHARS:
            break
        comment_blocks.append(block)
        used_len += len(block) + 1

    if len(comment_blocks) == 1:
        return base[:MAX_THREAD_CHARS]
    return f"{base}\n" + "\n".join(comment_blocks)


def _parse_reddit_replies(comment_data: dict[str, Any], depth: int) -> list[CommentNode]:
    if depth >= 2:
        return []
    replies_obj = comment_data.get("replies")
    if not isinstance(replies_obj, dict):
        return []
    children = ((replies_obj.get("data") or {}).get("children")) or []
    return _parse_reddit_listing(children, depth=depth + 1)


def _parse_reddit_listing(children: list[dict[str, Any]], depth: int = 0) -> list[CommentNode]:
    nodes: list[CommentNode] = []
    for child in children:
        if child.get("kind") != "t1":
            continue
        data = child.get("data") or {}
        nodes.append(
            CommentNode(
                author=str(data.get("author") or "[deleted]"),
                body=str(data.get("body") or ""),
                score=int(data["score"]) if data.get("score") is not None else None,
                replies=_parse_reddit_replies(data, depth),
            )
        )
    return nodes


def _parse_hn_children(children: list[dict[str, Any]], depth: int = 0) -> list[CommentNode]:
    if depth >= 2:
        return []
    nodes: list[CommentNode] = []
    for child in children:
        if child.get("type") != "comment":
            continue
        raw_html = str(child.get("text") or "")
        body = html_to_clean_text(raw_html) if raw_html else ""
        pts = child.get("points")
        nodes.append(
            CommentNode(
                author=str(child.get("author") or "[deleted]"),
                body=body,
                score=int(pts) if pts is not None else None,
                replies=_parse_hn_children(list(child.get("children") or []), depth=depth + 1),
            )
        )
    return nodes


class RedditHnCollector(BaseCollector):
    """Collector for Reddit JSON hot threads and Hacker News Algolia front page."""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        exists_fn: Callable[[str], Awaitable[bool]] | None = None,
        *,
        reddit_user_agent: str = USER_AGENT,
        reddit_client_id: str = "",
        reddit_client_secret: str = "",
        pace_sec: float = 1.5,
    ) -> None:
        self._owns_client = client is None
        self._client = client or build_safe_http_client()
        self._exists_fn = exists_fn
        self._reddit_user_agent = reddit_user_agent
        self._reddit_client_id = reddit_client_id.strip()
        self._reddit_client_secret = reddit_client_secret.strip()
        self._oauth_token: str | None = None
        self._oauth_expires_mono: float = 0.0
        self._pace_sec = pace_sec

    async def _reddit_request_context(self) -> tuple[str, dict[str, str]]:
        headers = {"User-Agent": self._reddit_user_agent}
        if not (self._reddit_client_id and self._reddit_client_secret):
            return "https://www.reddit.com", headers
        now = time.monotonic()
        if not self._oauth_token or now >= self._oauth_expires_mono:
            resp = await self._client.post(
                "https://www.reddit.com/api/v1/access_token",
                auth=(self._reddit_client_id, self._reddit_client_secret),
                data={"grant_type": "client_credentials"},
                headers=headers,
                timeout=15.0,
            )
            if resp.status_code == 429:
                raise CollectorRateLimitError("Reddit OAuth token endpoint 429")
            if resp.status_code >= 400:
                raise FetchError(f"Reddit OAuth failed with HTTP {resp.status_code}")
            payload = resp.json()
            token = str(payload.get("access_token") or "").strip()
            if not token:
                raise FetchError("Reddit OAuth response missing access_token")
            expires_in = max(120, int(payload.get("expires_in") or 3600))
            self._oauth_token = token
            self._oauth_expires_mono = now + expires_in - 60
        headers["Authorization"] = f"Bearer {self._oauth_token}"
        return "https://oauth.reddit.com", headers

    async def _get_json(self, url: str, *, headers: dict[str, str] | None = None) -> Any:
        _, _, _, body, _ = await safe_get_with_redirects(
            self._client,
            url,
            allowed_mimes=frozenset({"application/json", "text/javascript"}),
            headers=headers,
        )
        try:
            return json.loads(body.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise FetchError(f"Invalid JSON payload from {url}: {exc}") from exc

    async def _fetch_reddit_comments(
        self,
        base_url: str,
        post_id: str,
        headers: dict[str, str],
        throttled: bool,
        delay: bool,
    ) -> tuple[list[CommentNode], bool]:
        if throttled:
            return [], True
        if delay and self._pace_sec > 0:
            await asyncio.sleep(self._pace_sec)
        try:
            c_url = f"{base_url}/comments/{post_id}.json?sort=top&limit=50"
            c_payload = await self._get_json(c_url, headers=headers)
            if isinstance(c_payload, list) and len(c_payload) > 1:
                c_children = ((c_payload[1].get("data") or {}).get("children")) or []
                return _parse_reddit_listing(c_children), False
        except CollectorRateLimitError as exc:
            logger.warning("Reddit comment fetch 429 for %s: %s", post_id, exc)
            return [], True
        except (FetchError, httpx.HTTPError) as exc:
            logger.warning("Reddit comment fetch failed for %s: %s", post_id, exc)
        return [], False

    async def _collect_reddit(self, source: SourceConfig, ts_ms: int) -> list[CollectedItem]:
        if not source.subreddit:
            raise FetchError(f"Reddit source '{source.source_id}' missing subreddit", permanent=True)
        base_url, headers = await self._reddit_request_context()
        listing_url = f"{base_url}/r/{source.subreddit}/hot.json?limit={source.limit}"
        payload = await self._get_json(listing_url, headers=headers)
        children = ((payload.get("data") or {}).get("children")) or []

        items: list[CollectedItem] = []
        throttled = False
        for idx, child in enumerate(children[: source.limit]):
            post = child.get("data") or {}
            if post.get("stickied") or not post.get("id"):
                continue
            created_ms = int(float(post.get("created_utc") or 0) * 1000) or ts_ms
            score = int(post.get("score") or 0)
            num_comments = int(post.get("num_comments") or 0)
            if not passes_maturity_gate(source, created_at_ms=created_ms, now_ms=ts_ms, num_comments=num_comments, score=score):
                continue

            post_id = str(post["id"])
            discussion_url = f"https://www.reddit.com/r/{source.subreddit}/comments/{post_id}"
            url_hash = hash_canonical_url(discussion_url)
            if self._exists_fn is not None and url_hash and await self._exists_fn(url_hash):
                continue

            op_text = str(post.get("selftext") or "").strip()
            comments, throttled = await self._fetch_reddit_comments(base_url, post_id, headers, throttled, idx > 0)
            if not comments and len(op_text) < 80:
                continue

            ext_url = str(post.get("url_overridden_by_dest") or post.get("url") or "").strip() or None
            title = str(post.get("title") or post_id).strip()[:300]
            raw_text = serialize_thread(
                source_label=f"r/{source.subreddit}",
                title=title,
                score=score,
                num_comments=num_comments,
                external_url=ext_url,
                discussion_url=discussion_url,
                op_text=op_text,
                comments=comments,
            )
            items.append(
                CollectedItem(
                    source_type="reddit",
                    source_id=source.source_id,
                    external_id=post_id,
                    url=discussion_url,
                    title=title,
                    author=str(post.get("author") or "").strip()[:120] or None,
                    topic_hint=_topic_or_default(source.topic_hint),
                    published_at_ms=created_ms,
                    published_at_estimated=False,
                    raw_text=raw_text,
                )
            )
        return items

    async def _fetch_hn_details(
        self,
        obj_id: str,
        op_text: str,
        throttled: bool,
        delay: bool,
    ) -> tuple[str, list[CommentNode], bool]:
        if throttled:
            return op_text, [], True
        if delay and self._pace_sec > 0:
            await asyncio.sleep(self._pace_sec)
        try:
            item_payload = await self._get_json(f"https://hn.algolia.com/api/v1/items/{obj_id}")
            if not op_text and item_payload.get("text"):
                op_text = html_to_clean_text(str(item_payload["text"]))
            return op_text, _parse_hn_children(list(item_payload.get("children") or [])), False
        except CollectorRateLimitError as exc:
            logger.warning("HN item fetch 429 for %s: %s", obj_id, exc)
            return op_text, [], True
        except (FetchError, httpx.HTTPError) as exc:
            logger.warning("HN item fetch failed for %s: %s", obj_id, exc)
            return op_text, [], False

    async def _collect_hn(self, source: SourceConfig, ts_ms: int) -> list[CollectedItem]:
        feed_url = source.url or f"https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage={source.limit}"
        payload = await self._get_json(feed_url)
        hits = list(payload.get("hits") or [])[: source.limit]

        items: list[CollectedItem] = []
        throttled = False
        for idx, hit in enumerate(hits):
            obj_id = str(hit.get("objectID") or "").strip()
            if not obj_id:
                continue
            created_ms = int(float(hit.get("created_at_i") or 0) * 1000) or ts_ms
            score = int(hit.get("points") or 0)
            num_comments = int(hit.get("num_comments") or 0)
            if not passes_maturity_gate(source, created_at_ms=created_ms, now_ms=ts_ms, num_comments=num_comments, score=score):
                continue

            discussion_url = f"https://news.ycombinator.com/item?id={obj_id}"
            url_hash = hash_canonical_url(discussion_url)
            if self._exists_fn is not None and url_hash and await self._exists_fn(url_hash):
                continue

            op_text = html_to_clean_text(str(hit.get("story_text") or ""))
            op_text, comments, throttled = await self._fetch_hn_details(obj_id, op_text, throttled, idx > 0)
            if not comments and len(op_text) < 80:
                continue

            title = str(hit.get("title") or obj_id).strip()[:300]
            ext_url = str(hit.get("url") or "").strip() or None
            raw_text = serialize_thread(
                source_label="Hacker News",
                title=title,
                score=score,
                num_comments=num_comments,
                external_url=ext_url,
                discussion_url=discussion_url,
                op_text=op_text,
                comments=comments,
            )
            items.append(
                CollectedItem(
                    source_type="hn",
                    source_id=source.source_id,
                    external_id=obj_id,
                    url=discussion_url,
                    title=title,
                    author=str(hit.get("author") or "").strip()[:120] or None,
                    topic_hint=_topic_or_default(source.topic_hint),
                    published_at_ms=created_ms,
                    published_at_estimated=False,
                    raw_text=raw_text,
                )
            )
        return items

    async def collect(
        self,
        source: SourceConfig,
        *,
        now_ms: int | None = None,
    ) -> list[CollectedItem]:
        ts_ms = now_ms if now_ms is not None else now_utc_ms()
        if source.source_type == "reddit":
            return await self._collect_reddit(source, ts_ms)
        if source.source_type == "hn":
            return await self._collect_hn(source, ts_ms)
        raise FetchError(f"Unsupported source_type '{source.source_type}' for RedditHnCollector", permanent=True)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
