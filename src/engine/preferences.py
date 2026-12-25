"""Rank briefing candidates by what the reader follows, mutes and rates (L3).

The rules are fixed and explainable: a follow adds 2 points, ratings of similar stories move a
candidate by at most 1 point and fade over 30 days, and a mute hides everything except items of
score 9 and above, which stay as one-line briefs.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from typing import Any

from src.common.entity_ids import canonical_entity_id
from src.common.time_utils import now_utc_ms
from src.storage.db.preference_repo import PreferenceRepo

FOLLOW_BOOST = 2.0
MAX_VOTE_EFFECT = 1.0
VOTE_FADE_MS = 30 * 86_400_000
MUTE_EXCEPTION_SCORE = 9
IMPORTANT_SCORE = 8
MIN_UNFOLLOWED = 3
_VOTE_WEIGHTS = (("entities", 0.5), ("source", 0.25), ("topic", 0.1))


def _names(row: dict[str, Any]) -> set[str]:
    return {str(entity.get("canonical_id")) for entity in row.get("entities") or [] if isinstance(entity, dict)}


def _mentions(text: str, label: str) -> bool:
    """True when the text contains the label; Latin labels must match as whole words."""
    if label.isascii():
        return re.search(rf"(?<![a-z0-9]){re.escape(label.lower())}(?![a-z0-9])", text.lower()) is not None
    return label in text


class ReaderProfile:
    """The reader's preferences at one moment."""

    def __init__(self, preferences: list[dict[str, Any]], votes: list[dict[str, Any]], now_ms: int) -> None:
        self._follows = [row for row in preferences if row["kind"] == "follow"]
        self._mutes = [row for row in preferences if row["kind"] == "mute"]
        self._votes = votes
        self._now_ms = now_ms

    @property
    def has_follows(self) -> bool:
        """True when the reader follows anything at all."""
        return bool(self._follows)

    @staticmethod
    def _matches(preference: dict[str, Any], row: dict[str, Any]) -> bool:
        target = str(preference["target"])
        if preference["target_type"] == "topic":
            return target == row.get("topic")
        if preference["target_type"] == "source":
            return target == row.get("source_id")
        return target in _names(row) or _mentions(str(row.get("title_zh") or ""), str(preference["label"]))

    def _vote_effect(self, row: dict[str, Any]) -> float:
        total = 0.0
        for vote in self._votes:
            shared = {
                "entities": bool(_names(row) & set(vote["entities"])),
                "source": row.get("source_id") in vote["sources"],
                "topic": row.get("topic") == vote["topic"],
            }
            weight = next((weight for name, weight in _VOTE_WEIGHTS if shared[name]), 0.0)
            age = max(0, self._now_ms - int(vote["created_at_ms"]))
            total += int(vote["vote"]) * weight * max(0.0, 1.0 - age / VOTE_FADE_MS)
        return max(-MAX_VOTE_EFFECT, min(MAX_VOTE_EFFECT, total))

    def judge(self, row: dict[str, Any]) -> dict[str, Any]:
        """Return the row with ``rank_score``, ``followed`` (the reason, or empty) and ``muted``."""
        followed = next((pref for pref in self._follows if self._matches(pref, row)), None)
        mutes = [pref for pref in self._mutes if self._matches(pref, row)]
        if followed is not None and followed["target_type"] == "term":
            # Following a name says more than muting the section or source it appears in.
            mutes = [pref for pref in mutes if pref["target_type"] == "term"]
        label = str(followed["label"]) if followed is not None and not mutes else ""
        boost = (FOLLOW_BOOST if label else 0.0) + self._vote_effect(row)
        return {
            **row, "rank_score": int(row.get("importance_score") or 0) + boost, "followed": label,
            "muted": bool(mutes)}


async def load_profile(repo: PreferenceRepo, now_ms: int | None = None) -> ReaderProfile:
    """Read the reader's current preferences."""
    ref_ms = now_ms if now_ms is not None else now_utc_ms()
    return ReaderProfile(await repo.list_active(ref_ms), await repo.list_votes(ref_ms - VOTE_FADE_MS), ref_ms)


def term_target(text: str) -> str:
    """Return the entity id under which a typed name is stored."""
    return canonical_entity_id(text)


class PersonalizedIntelRepo:
    """An IntelRepo whose briefing candidates are judged and ordered by the reader's preferences."""

    def __init__(self, inner: Any, preferences: PreferenceRepo) -> None:
        self._inner = inner
        self._preferences = preferences

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def fetch_unassigned_for_digest(
        self, min_score: int, limit_per_topic: int = 25, *args: Any, **kwargs: Any
    ) -> dict[str, list[dict[str, Any]]]:
        """Evening candidates in the reader's order."""
        # Fetch deeper than asked, so a followed item can overtake others before the cut.
        rows = await self._inner.fetch_unassigned_for_digest(min_score, limit_per_topic * 2, *args, **kwargs)
        return await self._judge(rows, limit_per_topic, kwargs.get("now_ms"))

    async def fetch_recent_by_topic(self, *, limit_per_topic: int = 12, **kwargs: Any) -> dict[str, list[dict[str, Any]]]:
        """Morning candidates in the reader's order."""
        rows = await self._inner.fetch_recent_by_topic(limit_per_topic=limit_per_topic * 2, **kwargs)
        return await self._judge(rows, limit_per_topic, None)

    async def _judge(
        self, by_topic: dict[str, list[dict[str, Any]]], limit: int, now_ms: int | None
    ) -> dict[str, list[dict[str, Any]]]:
        profile = await load_profile(self._preferences, now_ms)
        judged: dict[str, list[dict[str, Any]]] = {}
        for topic, rows in by_topic.items():
            kept = [
                row for row in map(profile.judge, rows)
                if not row["muted"] or int(row["importance_score"]) >= MUTE_EXCEPTION_SCORE]
            kept.sort(key=lambda row: -row["rank_score"])  # stable: ties keep the newest first
            judged[topic] = kept[:limit]
        return judged


def rank_of(row: dict[str, Any]) -> float:
    """Return a candidate's rank: its importance adjusted by the reader's preferences, if judged."""
    return float(row.get("rank_score") or row.get("importance_score") or 0)


def is_muted(rows: Iterable[dict[str, Any]]) -> bool:
    """True when every judged report behind a story is muted."""
    flags = [bool(row["muted"]) for row in rows if "muted" in row]
    return bool(flags) and all(flags)


def followed_label(rows: Iterable[dict[str, Any]]) -> str:
    """Return the followed name that a story's reports match, or an empty string."""
    return next((str(row["followed"]) for row in rows if row.get("followed")), "")


def overlooked(
    by_topic: dict[str, list[dict[str, Any]]], planned: Collection[Collection[int]]
) -> list[dict[str, Any]]:
    """Return important candidates to add when a plan is mostly about what the reader follows.

    ``planned`` holds the entry ids of each planned story. The result brings the number of stories
    the reader does not follow up to three, as far as important ones exist.
    """
    rows = {int(row["id"]): row for topic_rows in by_topic.values() for row in topic_rows}
    if not any(row.get("followed") for row in rows.values()):
        return []
    others = sum(1 for ids in planned if not followed_label(rows[i] for i in ids if i in rows))
    used = {entry_id for ids in planned for entry_id in ids}
    candidates = [
        row for entry_id, row in rows.items()
        if entry_id not in used and not row.get("followed") and not row.get("muted")
        and int(row["importance_score"]) >= IMPORTANT_SCORE]
    candidates.sort(key=lambda row: (-rank_of(row), -int(row["published_at_ms"])))
    return candidates[: max(0, MIN_UNFOLLOWED - others)]
