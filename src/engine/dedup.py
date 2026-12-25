"""Deterministic 0-token deduplication and raw item ingestion service (L3)."""

from __future__ import annotations

import sqlite3
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from src.common.schemas import CollectedItem, IngestItemRequest
from src.common.topics import TOPIC_FALLBACK
from src.common.text_norm import compute_content_hash
from src.common.time_utils import now_utc_ms
from src.common.url_norm import hash_canonical_url


class RawRepoProtocol(Protocol):
    """Minimal L1 RawRepo contract required by DedupService."""

    async def find_duplicate(
        self,
        canonical_url_hash: str | None,
        source_id: str,
        external_id: str | None,
        content_hash: str | None,
    ) -> tuple[int, str] | None: ...

    @property
    def insert_raw(self) -> Callable[..., Awaitable[int]]: ...


def _extract_item_fields(
    item: CollectedItem | IngestItemRequest,
    ingested_at_ms: int,
) -> dict[str, Any]:
    """Normalize CollectedItem or IngestItemRequest into raw_items insert fields."""
    text_value = item.raw_text if isinstance(item, CollectedItem) else item.text
    if not text_value.strip():
        raise ValueError("Item text must not be blank")
    if isinstance(item, CollectedItem):
        raw_text = item.raw_text
        title = item.title
        topic_hint = item.topic_hint
        pub_ms = item.published_at_ms
        pub_est = item.published_at_estimated
    else:
        raw_text = item.text
        title = item.title or ""
        topic_hint = item.topic_hint or TOPIC_FALLBACK
        if item.published_at_ms is not None:
            pub_ms = item.published_at_ms
            pub_est = bool(item.published_at_estimated)
        else:
            pub_ms = ingested_at_ms
            pub_est = True

    body = raw_text.strip()
    title = title.strip()
    if not title:
        lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        title = (lines[0] if lines else body)[:120]

    ext_id = item.external_id.strip() if item.external_id and item.external_id.strip() else None
    url = item.url.strip() if item.url and item.url.strip() else None
    canonical_url_hash = hash_canonical_url(url)
    if canonical_url_hash is None and ext_id is None:
        raise ValueError("Item requires either a valid http(s) url or external_id")

    content_hash = compute_content_hash(raw_text)
    author = item.author.strip()[:120] if item.author and item.author.strip() else None

    return {
        "source_type": item.source_type,
        "source_id": item.source_id.strip(),
        "external_id": ext_id,
        "url": url,
        "canonical_url_hash": canonical_url_hash,
        "content_hash": content_hash,
        "topic_hint": topic_hint,
        "title": title[:300],
        "author": author,
        "published_at_ms": pub_ms,
        "published_at_estimated": pub_est,
        "ingested_at_ms": ingested_at_ms,
        "raw_text": raw_text,
        "char_count": len(raw_text),
    }


class DedupService:
    """0-token canonical URL, (source_id, external_id), and content-hash deduplicator."""

    def __init__(self, raw_repo: RawRepoProtocol) -> None:
        self._raw_repo = raw_repo

    async def ingest_if_new(
        self,
        item: CollectedItem | IngestItemRequest,
        ingested_at_ms: int | None = None,
    ) -> tuple[str, int, str | None]:
        """Insert item if unseen; return ('created'|'duplicate', raw_id, matched_by)."""
        ts_ms = ingested_at_ms if ingested_at_ms is not None else now_utc_ms()
        fields = _extract_item_fields(item, ts_ms)

        insert_if_new = getattr(self._raw_repo, "insert_raw_if_new", None)
        if callable(insert_if_new):
            raw_id, is_duplicate, matched_by = await insert_if_new(**fields)
            if is_duplicate:
                return "duplicate", raw_id, matched_by
            return "created", raw_id, None

        dup = await self._raw_repo.find_duplicate(
            fields["canonical_url_hash"],
            fields["source_id"],
            fields["external_id"],
            fields["content_hash"],
        )
        if dup is not None:
            return "duplicate", dup[0], dup[1]

        try:
            raw_id = await self._raw_repo.insert_raw(**fields)
            return "created", raw_id, None
        except sqlite3.IntegrityError:
            dup_after = await self._raw_repo.find_duplicate(
                fields["canonical_url_hash"],
                fields["source_id"],
                fields["external_id"],
                fields["content_hash"],
            )
            if dup_after is not None:
                return "duplicate", dup_after[0], dup_after[1]
            raise
