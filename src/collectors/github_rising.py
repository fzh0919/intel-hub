"""GitHub Rising Stars repository collector using official GitHub Search API (L2)."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from urllib.parse import quote_plus

import httpx

from src.collectors.base import BaseCollector, CollectorRateLimitError, FetchError
from src.collectors.url_fetcher import build_safe_http_client, safe_get_with_redirects
from src.common.schemas import VALID_TOPICS, CollectedItem, TopicType
from src.common.time_utils import ms_to_utc_dt, now_utc_ms, parse_datetime_to_ms
from src.common.url_norm import hash_canonical_url
from src.config import SourceConfig
from src.version import USER_AGENT

logger = logging.getLogger(__name__)

MAX_README_CHARS = 8_000


def _topic_or_default(topic: str) -> TopicType:
    return topic if topic in VALID_TOPICS else "tech_ai"  # type: ignore[return-value]


class GitHubRisingCollector(BaseCollector):
    """Discover newly created high-star GitHub repos and extract metadata + README."""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        exists_fn: Callable[[str], Awaitable[bool]] | None = None,
        *,
        github_token: str = "",
        user_agent: str = USER_AGENT,
    ) -> None:
        self._owns_client = client is None
        self._client = client or build_safe_http_client()
        self._exists_fn = exists_fn
        self._github_token = github_token.strip()
        self._user_agent = user_agent

    def _headers(self, *, accept: str) -> dict[str, str]:
        headers = {
            "Accept": accept,
            "User-Agent": self._user_agent,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._github_token:
            headers["Authorization"] = f"Bearer {self._github_token}"
        return headers

    async def _fetch_readme_excerpt(self, full_name: str) -> str:
        readme_url = f"https://api.github.com/repos/{full_name}/readme"
        try:
            _, _, _, body, _ = await safe_get_with_redirects(
                self._client,
                readme_url,
                allowed_mimes=frozenset({"application/vnd.github.raw+json", "text/plain", "text/markdown", "application/octet-stream"}),
                headers=self._headers(accept="application/vnd.github.raw+json"),
            )
            return body.decode("utf-8", errors="replace").strip()[:MAX_README_CHARS]
        except (FetchError, CollectorRateLimitError, httpx.HTTPError) as exc:
            logger.debug("README fetch skipped for %s: %s", full_name, exc)
            return ""

    def _build_query(self, source: SourceConfig, ts_ms: int) -> str:
        cutoff = (ms_to_utc_dt(ts_ms) - timedelta(days=source.days_back)).strftime("%Y-%m-%d")
        parts = [f"created:>={cutoff}", f"stars:>={source.min_stars}"]
        if source.language and source.language.strip():
            parts.append(f"language:{source.language.strip()}")
        return " ".join(parts)

    def _build_item(self, source: SourceConfig, repo: dict[str, Any], readme: str, ts_ms: int) -> CollectedItem | None:
        full_name = str(repo.get("full_name") or "").strip()
        html_url = str(repo.get("html_url") or "").strip()
        stars = int(repo.get("stargazers_count") or 0)
        forks = int(repo.get("forks_count") or 0)
        lang = str(repo.get("language") or "Unknown")
        desc = str(repo.get("description") or "").strip()
        topics = ", ".join(str(t) for t in (repo.get("topics") or [])[:8])
        lines = [
            f"[GITHUB RISING | stars={stars} | forks={forks} | lang={lang}]",
            f"Repository: {full_name}",
            f"URL: {html_url}",
        ]
        if desc:
            lines.append(f"Description: {desc}")
        if topics:
            lines.append(f"Topics: {topics}")
        if readme:
            lines.append(f"\n[README EXCERPT]\n{readme}")
        raw_text = "\n".join(lines).strip()
        if len(raw_text) < 50:
            return None
        created_ms = parse_datetime_to_ms(repo.get("created_at"))
        return CollectedItem(
            source_type="github_rising",
            source_id=source.source_id,
            external_id=str(repo.get("id") or full_name),
            url=html_url,
            title=f"{full_name} ({stars}★) — {desc[:120]}" if desc else f"{full_name} ({stars}★)",
            author=str((repo.get("owner") or {}).get("login") or "").strip()[:120] or None,
            topic_hint=_topic_or_default(source.topic_hint),
            published_at_ms=created_ms if created_ms is not None else ts_ms,
            published_at_estimated=created_ms is None,
            raw_text=raw_text,
        )

    async def collect(self, source: SourceConfig, *, now_ms: int | None = None) -> list[CollectedItem]:
        ts_ms = now_ms if now_ms is not None else now_utc_ms()
        query = quote_plus(self._build_query(source, ts_ms))
        url = f"https://api.github.com/search/repositories?q={query}&sort=stars&order=desc&per_page={source.limit}"
        _, _, _, body, _ = await safe_get_with_redirects(
            self._client,
            url,
            allowed_mimes=frozenset({"application/json"}),
            headers=self._headers(accept="application/vnd.github+json"),
        )
        try:
            payload: dict[str, Any] = json.loads(body.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise FetchError(f"Invalid GitHub search JSON: {exc}") from exc

        items: list[CollectedItem] = []
        for repo in (payload.get("items") or [])[: source.limit]:
            full_name = str(repo.get("full_name") or "").strip()
            html_url = str(repo.get("html_url") or "").strip()
            if not full_name or not html_url:
                continue
            url_hash = hash_canonical_url(html_url)
            if self._exists_fn is not None and url_hash and await self._exists_fn(url_hash):
                continue
            readme = await self._fetch_readme_excerpt(full_name)
            item = self._build_item(source, repo, readme, ts_ms)
            if item is not None:
                items.append(item)
        return items

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
