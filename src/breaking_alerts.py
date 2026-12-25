"""Tell the reader about a major event between briefings, rarely and never at night (L5)."""

from __future__ import annotations

import html
import logging
from typing import Any

from src.bot.preference_commands import ALERTS_KEY
from src.bot.replies import Button, Buttons
from src.common.text_norm import first_sentence
from src.common.time_utils import ms_to_uk_date, ms_to_uk_dt
from src.common.topics import TOPIC_FALLBACK
from src.engine.preferences import load_profile
from src.pipeline.evidence import independent_publishers
from src.storage.db.event_repo import EventRepo
from src.storage.db.intel_repo import IntelRepo
from src.storage.db.preference_repo import PreferenceRepo
from src.storage.db.state_repo import StateRepo

logger = logging.getLogger(__name__)

ALERT_SCORE = 9
MAX_PER_DAY = 3
MIN_PUBLISHERS = 2
QUIET_FROM = (22, 30)
QUIET_UNTIL = (7, 30)
_LOOKBACK_MS = 6 * 3_600_000
_SENT_PREFIX = "alert:"


def is_quiet(ts_ms: int) -> bool:
    """True during the hours in which nothing may ring."""
    moment = ms_to_uk_dt(ts_ms)
    clock = (moment.hour, moment.minute)
    return clock >= QUIET_FROM or clock < QUIET_UNTIL


class BreakingAlerts:
    """Finds events that pass every rule and sends each of them once."""

    def __init__(
        self, *, intel_repo: IntelRepo, event_repo: EventRepo, preferences: PreferenceRepo, state: StateRepo,
        telegram_client: Any, chat_id: int, excluded_source_ids: tuple[str, ...] = (),
    ) -> None:
        self._intel = intel_repo
        self._events = event_repo
        self._preferences = preferences
        self._state = state
        self._tg = telegram_client
        self._chat_id = chat_id
        self._excluded = excluded_source_ids

    async def run(self, now_ms: int) -> int:
        """Send what is due and return how many alerts went out."""
        if self._tg is None or await self._state.get(ALERTS_KEY) != "on" or is_quiet(now_ms):
            return 0
        today = ms_to_uk_date(now_ms)
        sent = {
            key.removeprefix(_SENT_PREFIX): day
            for key, (day, _) in (await self._state.get_prefix(_SENT_PREFIX)).items()}
        room = MAX_PER_DAY - sum(1 for day in sent.values() if day == today)
        if room <= 0:
            return 0
        count = 0
        for event_id, row, publishers in await self._candidates(now_ms):
            if count >= room:
                break
            if str(event_id) in sent:
                continue
            if not await self._send(row, publishers):
                break
            sent[str(event_id)] = today
            await self._state.set(f"{_SENT_PREFIX}{event_id}", today)
            count += 1
        return count

    async def _candidates(self, now_ms: int) -> list[tuple[int, dict[str, Any], int]]:
        by_topic = await self._intel.fetch_recent_by_topic(
            since_ms=now_ms - _LOOKBACK_MS, min_score=ALERT_SCORE, limit_per_topic=20,
            exclude_source_ids=self._excluded, exclude_claimed=True)
        profile = await load_profile(self._preferences, now_ms)
        rows = [profile.judge(row) for topic_rows in by_topic.values() for row in topic_rows]
        rows = [row for row in rows if not row["muted"] and (row["followed"] or row["topic"] == TOPIC_FALLBACK)]
        siblings = await self._events.siblings([int(row["id"]) for row in rows])
        found: dict[int, tuple[int, dict[str, Any], int]] = {}
        for row in sorted(rows, key=lambda item: -item["rank_score"]):
            reports = siblings.get(int(row["id"])) or []
            publishers = len(independent_publishers(reports))
            if publishers >= MIN_PUBLISHERS:
                event_id = int(reports[0]["event_id"])
                found.setdefault(event_id, (event_id, row, publishers))
        return list(found.values())

    async def _send(self, row: dict[str, Any], publishers: int) -> bool:
        reason = f"因为你关注{row['followed']}" if row["followed"] else "全球头条"
        text = (
            f"<b>突发 · {html.escape(str(row['title_zh']))}</b>\n"
            f"{html.escape(first_sentence(str(row.get('summary_zh') or ''), 160))}\n"
            f"<i>{publishers} 家独立来源 · {html.escape(reason)}</i>")
        buttons: Buttons = [
            [Button("看摘要", f"/entry {row['id']}"), Button("展开分析", f"/ask #{row['id']}")],
            [Button("关闭突发提醒", "/settings alerts off")]]
        delivered = await self._tg.deliver_digest(self._chat_id, chunks=[text], buttons=buttons)
        if not delivered:
            logger.warning("Breaking alert for entry #%s was not delivered; it stays due", row["id"])
        return bool(delivered)
