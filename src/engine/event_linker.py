"""Group entries that report the same event, and reuse extractions for reprints (L3)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable, Sequence
from typing import Any

from src.common.fingerprint import is_reprint, may_match, simhash
from src.common.schemas import NormalizedEntity
from src.common.story_match import is_same_event
from src.common.time_utils import now_utc_ms
from src.storage.db.event_repo import EventRepo

_EVENT_WINDOW_MS = 72 * 3_600_000
_REPRINT_WINDOW_MS = 48 * 3_600_000
_MAX_TEXT_COMPARISONS = 5
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
# Headlines that differ only in one of these words describe opposite or successive events.
_OPPOSITES: tuple[tuple[str, str], ...] = (
    ("加息", "降息"), ("上涨", "下跌"), ("上调", "下调"), ("批准", "否决"), ("开始", "结束"), ("达成", "破裂"),
    ("起诉", "撤诉"), ("收购", "放弃"), ("支持", "反对"), ("升至", "降至"), ("宣布", "取消"), ("加入", "退出"),
)


def describes_other_event(first: str, second: str) -> bool:
    """True when similar headlines contradict each other in a number or a direction."""
    numbers = [set(_NUMBER_RE.findall(headline)) for headline in (first, second)]
    if all(numbers) and not numbers[0] & numbers[1]:
        return True
    return any((left in first and right in second and right not in first)
               or (right in first and left in second and left not in first) for left, right in _OPPOSITES)


def find_event(title: str, entities: Iterable[Any], candidates: Sequence[dict[str, Any]]) -> int | None:
    """Return the event of the first candidate that clearly reports the same thing.

    Unclear cases stay separate: a missed merge costs a duplicate, a wrong one hides a story.
    """
    signature = {"headline": title, "entities": list(entities)}
    for candidate in candidates:
        other = {"headline": candidate["title_zh"], "entities": candidate["entities"]}
        if is_same_event(signature, other) and not describes_other_event(title, candidate["title_zh"]):
            return int(candidate["event_id"])
    return None


class EventLinker:
    """Used by the background worker before and after an item is extracted."""

    def __init__(self, repo: EventRepo) -> None:
        self._repo = repo

    async def reuse_extraction(self, row: dict[str, Any], *, prompt_version: str) -> int | None:
        """Copy the extraction of an article that was already processed; None when there is none."""
        text = str(row.get("raw_text") or "")
        fingerprint = await asyncio.to_thread(simhash, text)
        if fingerprint is None:
            return None
        now_ms = now_utc_ms()
        known = await self._repo.recent_fingerprints(now_ms - _REPRINT_WINDOW_MS)
        close = [raw_id for raw_id, other in known if raw_id != int(row["id"]) and may_match(fingerprint, other)]
        for raw_id in close[:_MAX_TEXT_COMPARISONS]:
            if not await asyncio.to_thread(is_reprint, text, await self._repo.raw_text(raw_id)):
                continue
            entry_id = await self._repo.copy_extraction(
                from_raw_id=raw_id, to_raw_id=int(row["id"]), prompt_version=prompt_version,
                published_at_ms=int(row["published_at_ms"]), now_ms=now_ms)
            if entry_id is not None:
                return entry_id
        return None

    async def link_entry(
        self, entry_id: int, *, title: str, topic: str, entities: Sequence[NormalizedEntity], row: dict[str, Any]
    ) -> int:
        """Attach a new entry to the event it reports and remember its text."""
        published = int(row["published_at_ms"])
        names = [{"canonical_id": entity.canonical_id, "display_name": entity.display_name} for entity in entities]
        candidates = await self._repo.entries_sharing_entities(
            [entity.canonical_id for entity in entities],
            since_ms=published - _EVENT_WINDOW_MS, until_ms=published + _EVENT_WINDOW_MS)
        event_id = await self._repo.link(
            entry_id, find_event(title, names, candidates), title=title, topic=topic, published_at_ms=published)
        fingerprint = await asyncio.to_thread(simhash, str(row.get("raw_text") or ""))
        if fingerprint is not None:
            await self._repo.save_fingerprint(int(row["id"]), fingerprint)
        return event_id
