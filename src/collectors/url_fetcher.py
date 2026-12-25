"""Pure-Python HTML-to-text extraction and ad-hoc URL fetcher (L2)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Literal

import httpx
from bs4 import BeautifulSoup
from trafilatura import extract

from src.common.schemas import CollectedItem, SourceType
from src.common.topics import TOPIC_FALLBACK, TopicType
from src.common.text_norm import is_antibot_or_too_short, truncate_head_mid_tail
from src.common.time_utils import now_utc_ms, parse_datetime_to_ms
from src.collectors.base import MAX_COLLECTED_CHARS, FetchError, settle_published_ms
from src.collectors.http_safe import (
    ALLOWED_MIMES,
    ALLOWED_PORTS,
    DEFAULT_TIMEOUT_SEC,
    MAX_HTML_BYTES,
    MAX_REDIRECTS,
    SafeAsyncHTTPTransport,
    SafeNetworkBackend,
    _HTTPCORE_EXC_MAP,
    _map_httpcore_exception,
    _read_bounded_stream,
    _SafeAsyncResponseStream,
    build_safe_http_client,
    safe_get_with_redirects,
    validate_public_url,
)
from src.collectors.text_decoding import decode_body

logger = logging.getLogger(__name__)

ArticleExtractor = Literal["auto", "builtin"]
_MIN_ARTICLE_CHARS = 400
_NOISE_TAGS = ("script", "style", "noscript", "svg", "iframe", "nav", "header", "footer", "aside", "form", "button")
_MULTI_NL_RE = re.compile(r"\n{3,}")
_LINE_WS_RE = re.compile(r"[ \t\r\f\v]+")


def _extract_jsonld_date(soup: BeautifulSoup) -> int | None:
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw_json = script.string or script.get_text()
        if not raw_json or not raw_json.strip():
            continue
        try:
            payload = json.loads(raw_json)
        except ValueError as exc:
            logger.debug("Ignoring invalid JSON-LD block: %s", exc)
            continue
        items = payload if isinstance(payload, list) else [payload]
        for obj in items:
            if not isinstance(obj, dict):
                continue
            graph = obj.get("@graph")
            candidates = graph if isinstance(graph, list) else [obj]
            for node in candidates:
                if isinstance(node, dict):
                    ms = parse_datetime_to_ms(str(node.get("datePublished") or node.get("dateCreated") or ""))
                    if ms is not None:
                        return ms
    return None


def _extract_published_ms(soup: BeautifulSoup) -> int | None:
    jsonld_ms = _extract_jsonld_date(soup)
    if jsonld_ms is not None:
        return jsonld_ms
    meta_specs: tuple[dict[str, Any], ...] = (
        {"property": "article:published_time"},
        {"name": "pubdate"},
        {"name": "publishdate"},
        {"name": "date"},
        {"itemprop": "datePublished"},
    )
    for attrs in meta_specs:
        tag = soup.find("meta", attrs=attrs)
        if tag and tag.get("content"):
            ms = parse_datetime_to_ms(str(tag["content"]))
            if ms is not None:
                return ms
    time_tag = soup.find("time", attrs={"datetime": True})
    if time_tag:
        return parse_datetime_to_ms(str(time_tag["datetime"]))
    return None


def _clean_soup_text(node: Any) -> str:
    raw = node.get_text(separator="\n")
    lines = [_LINE_WS_RE.sub(" ", line).strip() for line in raw.splitlines()]
    non_empty = [line for line in lines if line]
    return _MULTI_NL_RE.sub("\n\n", "\n".join(non_empty)).strip()


def _extract_main_text(soup: BeautifulSoup) -> str:
    """Decompose boilerplate tags and return the best article/main/body text block."""
    for tag in soup.find_all(_NOISE_TAGS):
        tag.decompose()
    for candidate in (soup.find("article"), soup.find("main")):
        if candidate is not None:
            text = _clean_soup_text(candidate)
            if len(text) >= _MIN_ARTICLE_CHARS:
                return text
    return _clean_soup_text(soup.body or soup)


def extract_article_text(html_text: str, engine: ArticleExtractor = "auto") -> str:
    """Return the article without menus, teasers and banners.

    trafilatura separates them best but returns little or nothing for some pages; the plain
    tag-based extraction then takes over.
    """
    if engine == "auto":
        try:
            text = extract(html_text, include_comments=False, include_tables=True, output_format="txt") or ""
        except Exception as exc:  # malformed pages must not lose the item
            logger.warning("trafilatura failed; using the built-in extraction: %s", type(exc).__name__)
            text = ""
        if len(text) >= _MIN_ARTICLE_CHARS:
            return text.strip()
    return _extract_main_text(BeautifulSoup(html_text, "html.parser"))


def html_to_clean_text(html_text: str) -> str:
    """Strip boilerplate tags via pure-Python html.parser and return normalized text."""
    if not html_text or not html_text.strip():
        return ""
    return _extract_main_text(BeautifulSoup(html_text, "html.parser"))


def extract_html_metadata(html_text: str, engine: ArticleExtractor = "auto") -> tuple[str | None, str, int | None, bool]:
    """Extract (title, clean_text, published_at_ms, published_at_estimated) from HTML."""
    soup = BeautifulSoup(html_text, "html.parser")
    og_title = soup.find("meta", attrs={"property": "og:title"})
    raw_title = (
        str(og_title["content"]).strip()
        if og_title and og_title.get("content")
        else (soup.title.get_text(strip=True) if soup.title else "")
    )
    title = raw_title[:300] if raw_title else None
    pub_ms = _extract_published_ms(soup)
    clean_text = extract_article_text(html_text, engine)
    return title, truncate_head_mid_tail(clean_text, MAX_COLLECTED_CHARS), pub_ms, pub_ms is None


class UrlFetcher:
    """SSRF-safe ad-hoc URL fetcher for Telegram /add and RSS full-text fallback."""

    def __init__(self, client: httpx.AsyncClient | None = None, *, article_extractor: ArticleExtractor = "auto") -> None:
        self._article_extractor = article_extractor
        self._owns_client = client is None
        self._client = client or build_safe_http_client()
        self._parse_sem = asyncio.Semaphore(1)

    async def fetch_url(
        self,
        raw_url: str,
        *,
        source_id: str = "telegram_adhoc",
        source_type: SourceType = "url",
        topic_hint: TopicType = TOPIC_FALLBACK,
        now_ms: int | None = None,
    ) -> CollectedItem:
        """Fetch URL safely, strip HTML boilerplate, and emit a CollectedItem."""
        ts_ms = now_ms if now_ms is not None else now_utc_ms()
        final_url, _, mime, body, headers = await safe_get_with_redirects(self._client, raw_url)
        decoded = decode_body(body, headers.get("content-type"))

        if mime == "text/plain":
            title: str | None = None
            clean_text = truncate_head_mid_tail(decoded.strip(), MAX_COLLECTED_CHARS)
            pub_ms, pub_est = ts_ms, True
        else:
            async with self._parse_sem:
                title, clean_text, extracted_pub_ms, _ = await asyncio.to_thread(
                    extract_html_metadata, decoded, self._article_extractor
                )
            pub_ms, pub_est = settle_published_ms(extracted_pub_ms, ts_ms)

        if len(clean_text.strip()) < 50 or is_antibot_or_too_short(clean_text, min_chars=50):
            raise FetchError(f"Fetched text too short or anti-bot stub at {final_url}")

        resolved_title = title or clean_text.splitlines()[0][:120]
        return CollectedItem(
            source_type=source_type,
            source_id=source_id,
            url=final_url,
            title=resolved_title[:300],
            topic_hint=topic_hint,
            published_at_ms=pub_ms,
            published_at_estimated=pub_est,
            raw_text=clean_text,
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
