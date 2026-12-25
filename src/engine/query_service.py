"""Unified retrieval and ranking service for /ask and internal HTTP API (L3)."""

from __future__ import annotations

import math
import re
from typing import Any

from src.common.date_window import DateWindow, find_date_window
from src.common.time_utils import now_utc_ms
from src.common.entity_ids import canonical_entity_id
from src.config import AliasEntry
from src.storage.db.digest_repo import DigestRepo
from src.storage.db.event_repo import EventRepo
from src.storage.db.entity_repo import EntityRepo
from src.storage.db.intel_repo import IntelRepo

_TODAY_INTENT_RE = re.compile(r"(?:今天|今日|today)", re.IGNORECASE)
_RECENT_INTENT_RE = re.compile(r"(?:昨天|最近|最新|近期|latest|recent)", re.IGNORECASE)
_WEEK_INTENT_RE = re.compile(r"(?:本周|这周|这一周|this\s+week)", re.IGNORECASE)
_TIME_WORD_RE = re.compile(
    r"(?:今天|今日|最近|最新|近期|本周|这周|这一周|昨天|today|latest|recent|this\s+week)", re.IGNORECASE
)
_QUESTION_FILLER_RE = re.compile(
    r"(?:有什么|有哪些|什么|哪些|怎么|如何|多少|是否|帮我|请|告诉我|一下|关于|发生|大事|要闻|重点|重要|事情|事件|新闻|消息|资讯|热点|头条|内容|动态)"
    r"|[的了吗呢我你]"
)
# A question that names only a period is answered from this many of its entries.
_PERIOD_POOL = 200
_LOOSE_POOL = 30
_ANY_ID = 2**62
_MAX_PER_EVENT = 2
_MIN_SHARED_WORDS = 0.35
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_ASCII_WORD_RE = re.compile(r"[a-z0-9]{2,}")


class QueryService:
    """L3 query facade shared by Telegram /ask, /entity, /digest and HTTP :8100."""

    def __init__(
        self,
        intel_repo: IntelRepo,
        entity_repo: EntityRepo,
        digest_repo: DigestRepo,
        alias_lookup: dict[str, AliasEntry] | None = None,
        story_repo: Any | None = None,
        event_repo: EventRepo | None = None,
    ) -> None:
        self.intel_repo = intel_repo
        self.entity_repo = entity_repo
        self.digest_repo = digest_repo
        self.story_repo = story_repo
        self.event_repo = event_repo
        self._alias_lookup: dict[str, AliasEntry] = {
            k.strip().lower(): v for k, v in (alias_lookup or {}).items() if k.strip()
        }

    def entity_id(self, raw_id: str | None) -> str | None:
        """Return the stored id of a typed entity name, following configured aliases."""
        if raw_id is None:
            return None
        cleaned = raw_id.strip()
        if not cleaned:
            return None
        entity_id = canonical_entity_id(cleaned)
        alias_hit = self._alias_lookup.get(cleaned.lower()) or self._alias_lookup.get(entity_id.lower())
        return canonical_entity_id(alias_hit.canonical_id) if alias_hit else entity_id or cleaned

    async def search_intel(
        self,
        *,
        topic: str | None = None,
        canonical_id: str | None = None,
        entity_type: str | None = None,
        q: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
        min_score: int = 1,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        """Search distilled intel entries with alias-aware entity filtering."""
        resolved_entity = self.entity_id(canonical_id)
        return await self.intel_repo.query_intel(
            topic=topic,
            canonical_id=resolved_entity,
            entity_type=entity_type,
            q=q,
            since_ms=since_ms,
            until_ms=until_ms,
            min_score=min_score,
            limit=limit,
            offset=offset,
        )

    async def list_entries(
        self, *, canonical_id: str | None = None, before_id: int | None = None, **filters: Any
    ) -> list[dict[str, Any]]:
        """List entries in the order they were added, newest first."""
        _, rows = await self.intel_repo.query_intel(
            canonical_id=self.entity_id(canonical_id), before_id=before_id or _ANY_ID, **filters)
        return rows

    async def get_entity_timeline(
        self,
        canonical_id: str,
        *,
        days: int = 30,
        min_score: int = 6,
        limit: int = 30,
        now_ms: int | None = None,
    ) -> dict[str, Any] | None:
        """Fetch chronological entity timeline, resolving known aliases first."""
        resolved = self.entity_id(canonical_id)
        if not resolved:
            return None
        return await self.entity_repo.get_entity_timeline(
            resolved,
            days=days,
            min_score=min_score,
            limit=limit,
            now_ms=now_ms,
        )

    async def get_latest_digest(self, uk_date: str | None = None) -> dict[str, Any] | None:
        """Fetch a digest by exact run key/date, falling back to that date's latest edition."""
        digest = await self.digest_repo.get_digest(uk_date=uk_date)
        if digest is None and uk_date is not None and len(uk_date) == 10:
            digest = await self.digest_repo.get_digest(uk_date=f"{uk_date}-pm")
            if digest is None:
                digest = await self.digest_repo.get_digest(uk_date=f"{uk_date}-am")
        return digest

    def _expand_aliases_in_query(self, query: str) -> str:
        lowered = query.lower()
        extras: list[str] = []
        for alias, entry in self._alias_lookup.items():
            if len(alias) < 2:
                continue
            if alias.isascii():
                hit = re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", lowered) is not None
            else:
                hit = alias in lowered
            if hit:
                cid = entry.canonical_id
                if cid.lower() not in lowered and cid not in extras:
                    extras.append(cid)
        return f"{query} {' '.join(extras[:3])}".strip() if extras else query

    @staticmethod
    def _content_terms(query: str) -> list[str]:
        """Extract content terms from a recency query after stripping time words and fillers."""
        cleaned = _QUESTION_FILLER_RE.sub(" ", _TIME_WORD_RE.sub(" ", query))
        terms: list[str] = list(_ASCII_WORD_RE.findall(cleaned.lower()))
        for run in _CJK_RUN_RE.findall(cleaned):
            if len(run) <= 4:
                terms.append(run)
            else:
                terms.extend(run[i : i + 2] for i in range(len(run) - 1))
        return list(dict.fromkeys(terms))

    @staticmethod
    def _matches_content_terms(item: dict[str, Any], terms: list[str]) -> bool:
        text = " ".join(str(item.get(k) or "") for k in ("title_zh", "summary_zh", "entities_text")).lower()
        for term in terms:
            if term.isascii():
                if re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", text):
                    return True
            elif term in text:
                return True
        return False

    @staticmethod
    def _recency_window_hours(query: str) -> int | None:
        if _TODAY_INTENT_RE.search(query):
            return 24
        if _RECENT_INTENT_RE.search(query):
            return 72
        if _WEEK_INTENT_RE.search(query):
            return 168
        return None

    async def _append_recency_fallback(
        self,
        candidates: list[dict[str, Any]],
        *,
        terms: list[str],
        top_k: int,
        since_ms: int,
        until_ms: int | None = None,
    ) -> set[int]:
        """Append rows of the period that match expanded content terms; return their ids."""
        fetch_limit = max(50, top_k * 6) if terms else _PERIOD_POOL
        _, recent = await self.intel_repo.query_intel(
            since_ms=since_ms, until_ms=until_ms, min_score=5, limit=fetch_limit
        )
        if not terms:
            recent = sorted(recent, key=lambda item: int(item["importance_score"]), reverse=True)
        seen_ids = {int(c["id"]) for c in candidates}
        fallback_ids: set[int] = set()
        for item in recent:
            if len(candidates) >= top_k:
                break
            if int(item["id"]) in seen_ids:
                continue
            if terms and not self._matches_content_terms(item, terms):
                continue
            candidates.append({**item, "bm25_score": 0.0})
            fallback_ids.add(int(item["id"]))
            seen_ids.add(int(item["id"]))
        return fallback_ids

    async def _search_period(
        self, window: DateWindow, topic: str, *, top_k: int
    ) -> tuple[list[dict[str, Any]], set[int]]:
        """Find entries published within a period; a question without a topic gets the most important ones."""
        expanded = self._expand_aliases_in_query(topic)
        terms = self._content_terms(expanded)
        hits: list[dict[str, Any]] = []
        if terms:
            hits = await self.intel_repo.search_fts_or_like(
                expanded, limit=max(30, top_k * 3), since_ms=window.start_ms, until_ms=window.end_ms
            )
        fallback_ids: set[int] = set()
        if len(hits) < 3:
            fallback_ids = await self._append_recency_fallback(
                hits, terms=terms, top_k=top_k, since_ms=window.start_ms, until_ms=window.end_ms - 1
            )
        return hits, fallback_ids

    async def _search_similar(self, query: str, *, limit: int) -> list[dict[str, Any]]:
        """Search by shared words when no phrase of the question occurs in the archive."""
        terms = self._content_terms(query)
        if len(terms) < 3:
            return []
        needed = max(2, math.ceil(len(terms) * _MIN_SHARED_WORDS))
        return await self.intel_repo.search_overlap(terms[:24], min_matches=needed, limit=limit)

    async def _find_candidates(
        self, query: str, *, top_k: int, ref_ms: int
    ) -> tuple[list[dict[str, Any]], set[int]]:
        window, topic = find_date_window(query, ref_ms)
        if window is not None:
            hits, fallback_ids = await self._search_period(window, topic, top_k=top_k)
            if hits:
                return hits, fallback_ids
        expanded_q = self._expand_aliases_in_query(query)
        candidates = await self.intel_repo.search_fts_or_like(expanded_q, limit=max(30, top_k * 3))
        if not candidates:
            candidates = await self._search_similar(expanded_q, limit=top_k)
        window_hours = self._recency_window_hours(query)
        if window_hours is None or len(candidates) >= 3:
            return candidates, set()
        fallback_ids = await self._append_recency_fallback(
            candidates, terms=self._content_terms(expanded_q), top_k=top_k,
            since_ms=ref_ms - window_hours * 3_600_000,
        )
        return candidates, fallback_ids

    async def retrieve_for_ask(
        self,
        query: str,
        top_k: int = 8,
        *,
        now_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve candidates (within the asked period when one is named), then re-rank."""
        ref_ms = now_ms if now_ms is not None else now_utc_ms()
        candidates, fallback_ids = await self._find_candidates(query, top_k=top_k, ref_ms=ref_ms)
        if not candidates:
            return []

        fts_scores = [float(c["bm25_score"]) for c in candidates if float(c.get("bm25_score", 0.0)) < 0.0]
        best_bm25 = min(fts_scores) if fts_scores else 0.0
        worst_bm25 = max(fts_scores) if fts_scores else 0.0

        scored: list[tuple[float, int, dict[str, Any]]] = []
        for item in candidates:
            item_id = int(item["id"])
            raw_bm25 = float(item.get("bm25_score", 0.0))
            if raw_bm25 < 0.0:
                bm25_norm = (
                    1.0
                    if best_bm25 == worst_bm25
                    else 0.3 + 0.7 * (worst_bm25 - raw_bm25) / (worst_bm25 - best_bm25)
                )
            elif item_id in fallback_ids:
                bm25_norm = 0.15
            else:
                bm25_norm = 0.5
            age_days = max(0.0, (ref_ms - int(item["published_at_ms"])) / 86_400_000.0)
            recency = math.exp(-age_days / 30.0)
            importance = float(item["importance_score"]) / 10.0
            rank_score = 0.55 * bm25_norm + 0.25 * importance + 0.20 * recency
            item_copy = dict(item)
            item_copy["rank_score"] = round(rank_score, 4)
            scored.append((rank_score, int(item["published_at_ms"]), item_copy))

        scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
        return (await self._limit_per_event([row[2] for row in scored]))[:top_k]

    async def _limit_per_event(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Keep the best few reports of each event, so that one story cannot crowd out the rest."""
        if self.event_repo is None:
            return rows
        siblings = await self.event_repo.siblings([int(row["id"]) for row in rows])
        kept: list[dict[str, Any]] = []
        per_event: dict[int, int] = {}
        for row in rows:
            entry_id = int(row["id"])
            event = int(siblings[entry_id][0]["id"]) if entry_id in siblings else entry_id
            per_event[event] = per_event.get(event, 0) + 1
            if per_event[event] <= _MAX_PER_EVENT:
                kept.append(row)
        return kept

    async def find_entries(
        self, keywords: str, *, topic: str | None = None, since_ms: int | None = None,
        until_ms: int | None = None, limit: int = 6, offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        """Page through entries that match every keyword, or else through those that match any."""
        total, rows = await self.intel_repo.query_intel(
            q=keywords, topic=topic, since_ms=since_ms, until_ms=until_ms, limit=limit, offset=offset)
        if total or not keywords:
            return total, rows
        loose = await self.intel_repo.search_fts_or_like(
            self._expand_aliases_in_query(keywords), limit=_LOOSE_POOL, since_ms=since_ms,
            until_ms=until_ms + 1 if until_ms is not None else None)
        matching = [row for row in loose if topic is None or row["topic"] == topic]
        return len(matching), matching[offset : offset + limit]

    async def list_latest_stories(self) -> list[dict[str, Any]]:
        """Return the items of the latest day with a briefing, newest issue first."""
        return await self.story_repo.list_latest_day() if self.story_repo is not None else []

    async def list_issue_stories(self, run_key: str) -> list[dict[str, Any]]:
        """Return the items of one issue."""
        return await self.story_repo.list_stories_for_run(run_key) if self.story_repo is not None else []

    async def list_storyline(self, story_code: str, *, uk_date: str | None = None) -> list[dict[str, Any]]:
        """Return the reports of the storyline a briefing item belongs to, oldest first."""
        story = await self.story_repo.get_story_by_code(story_code, uk_date=uk_date) if self.story_repo else None
        return await self.story_repo.list_storyline(story) if self.story_repo and story else []

    async def list_reports(self, intel_id: int) -> list[dict[str, Any]]:
        """Return every entry about the same event, oldest first."""
        if self.event_repo is None:
            return []
        return (await self.event_repo.siblings([intel_id])).get(intel_id, [])

    async def split_report(self, intel_id: int) -> bool:
        """Separate an entry from an event it was merged into by mistake."""
        return self.event_repo is not None and await self.event_repo.split(intel_id) is not None

    async def merge_stats(self, since_ms: int) -> dict[str, int]:
        """Count recent entries, the events they form and the reprints among them."""
        return await self.event_repo.merge_stats(since_ms) if self.event_repo is not None else {}

    async def get_entry_for_deep_ask(self, intel_id: int) -> dict[str, Any] | None:
        """Load one intel entry with its full raw_text/comments for /ask #<id>."""
        return await self.intel_repo.get_entry_with_raw(intel_id)

    async def get_story_for_deep_ask(
        self, story_code: str, *, uk_date: str | None = None
    ) -> dict[str, Any] | None:
        """Load a digest story (E3/M2) with up to 6 linked raw entries for /ask deep-dive."""
        if self.story_repo is None:
            return None
        story = await self.story_repo.get_story_by_code(story_code, uk_date=uk_date)
        if not story:
            return None
        if story.get("entry_ids"):
            story["linked_entries"] = await self.intel_repo.get_entries_with_raw(story["entry_ids"][:6])
        return story
