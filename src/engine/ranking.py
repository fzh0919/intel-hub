"""Score, order and pick the events of one briefing (L3). Pure functions: no model calls, no storage."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from src.common.topics import topic_cap
from src.config import RankingConfig, RankingWeights

Basis = Literal["fact", "claim", "opinion", "rumour"]

HOUR_MS = 3_600_000

# Candidate pool.
FRESH_HOURS = 24
MAX_AGE_HOURS = 72
OLDER_MIN_IMPORTANCE = 8
ALWAYS_KEEP_IMPORTANCE = 9
CANDIDATE_LIMIT = 300

# Base score.
SCORE_SCALE = 100.0
MAX_RATING = 3
TOP_FLOOR = 70.0
WORLD_FLOOR = 37.0  # below 38.3, the score of clear news about the reader's region or interests
PUBLISHER_BONUS = 2.0
PUBLISHER_BONUS_MAX = 6.0
FOLLOW_BONUS = 10.0
HOT_PUBLISHERS = 4
UNCONFIRMED_BASES: tuple[Basis, ...] = ("opinion", "rumour")

# Discounts: (oldest age in hours, factor), by basis, and by position within a theme.
AGE_FACTORS: tuple[tuple[int, float], ...] = ((24, 1.0), (48, 0.8), (72, 0.6))
BASIS_FACTORS: dict[Basis, float] = {"fact": 1.0, "claim": 0.90, "opinion": 0.75, "rumour": 0.65}
CONFIRMED_CLAIM_PUBLISHERS = 2
THEME_DECAY: tuple[float, ...] = (1.0, 1.0, 0.7, 0.5, 0.35)
MIN_TOTAL_FACTOR = 0.55

# Score lines and size limits of the two briefings.
MORNING_LINE = 32.0
MORNING_MAX = 14
EVENING_DEEP_LINE = 42.0
EVENING_DEEP_HOT_LINE = 40.0
EVENING_DEEP_MAX = 8
EVENING_DEEP_HOT_MAX = 10
EVENING_DEEP_MIN = 4
EVENING_DEEP_FILL_LINE = 37.0
EVENING_BRIEF_LINE = 30.0
EVENING_TOTAL_MAX = 18
NO_TOPIC_CAP = 1_000


@dataclass(frozen=True, slots=True)
class DeskEvent:
    """One event from the editor desk, with every report that belongs to it."""

    entry_ids: tuple[int, ...]  # all members; the first one is the lead report
    fact: str
    theme: str
    world: int
    reader: int
    interest: int
    novelty: int
    basis: Basis
    topic: str  # the lead report's section
    publishers: int = 1  # independent outlets
    newest_ms: int = 0  # publish time of the newest member
    followed: bool = False
    muted: bool = False
    fallback_score: float | None = None  # base score of a report the model left out

    @property
    def lead_id(self) -> int:
        return self.entry_ids[0]


@dataclass(frozen=True, slots=True)
class Placed:
    """An event with its final score."""

    event: DeskEvent
    base: float
    factor: float
    score: float
    hot: bool


def effective_weights(config: RankingConfig) -> RankingWeights:
    """Drop the ratings this reader did not set up and spread their weight over the rest.

    The result always adds up to 100, so the score lines keep their meaning.
    """
    raw = config.weights.model_dump()
    unused = [name for name, text in (("reader", config.reader_region), ("interest", config.interests)) if not text]
    kept = {name: 0.0 if name in unused else value for name, value in raw.items()}
    if not sum(kept.values()):
        defaults = RankingWeights().model_dump()
        kept = {name: 0.0 if name in unused else value for name, value in defaults.items()}
    total = sum(kept.values())
    return RankingWeights(**{name: value * SCORE_SCALE / total for name, value in kept.items()})


def _newest_first(row: dict[str, Any]) -> tuple[int, int, int]:
    return (-row["published_at_ms"], -row["importance_score"], row["id"])


def _balanced(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order by score; within one score, take turns between sources, newest first."""
    turns: Counter[tuple[int, str]] = Counter()
    keyed: list[tuple[tuple[int, int, int, int], dict[str, Any]]] = []
    for row in sorted(rows, key=_newest_first):
        slot = (row["importance_score"], str(row["source_id"]))
        keyed.append(((-slot[0], turns[slot], -row["published_at_ms"], row["id"]), row))
        turns[slot] += 1
    return [row for _, row in sorted(keyed, key=lambda pair: pair[0])]


def trim_candidates(
    rows: list[dict[str, Any]], *, now_ms: int, limit: int = CANDIDATE_LIMIT
) -> list[dict[str, Any]]:
    """Choose the reports the editor desk reads: by score, then newest, then id.

    Reports scoring 9 or more are always kept, even past the limit. Fresh reports come next,
    then older 8s: those of 24-48 hours before those of 48-72 hours.
    """
    top: list[dict[str, Any]] = []
    fresh: list[dict[str, Any]] = []
    day_old: list[dict[str, Any]] = []
    two_days_old: list[dict[str, Any]] = []
    for row in rows:
        age = now_ms - row["published_at_ms"]
        score = row["importance_score"]
        if age > MAX_AGE_HOURS * HOUR_MS or (age > FRESH_HOURS * HOUR_MS and score < OLDER_MIN_IMPORTANCE):
            continue
        if score >= ALWAYS_KEEP_IMPORTANCE:
            top.append(row)
        elif age <= FRESH_HOURS * HOUR_MS:
            fresh.append(row)
        elif age <= 2 * FRESH_HOURS * HOUR_MS:
            day_old.append(row)
        else:
            two_days_old.append(row)
    rest = _balanced(fresh) + sorted(day_old, key=_newest_first) + sorted(two_days_old, key=_newest_first)
    kept = top + rest[: max(0, limit - len(top))]
    return sorted(kept, key=lambda row: (-row["importance_score"], -row["published_at_ms"], row["id"]))


def _is_fresh(event: DeskEvent, now_ms: int) -> bool:
    return now_ms - event.newest_ms <= FRESH_HOURS * HOUR_MS


def _base_score(event: DeskEvent, weights: RankingWeights, now_ms: int) -> float:
    if event.fallback_score is not None:
        base = event.fallback_score
    else:
        base = (
            weights.world * event.world
            + weights.reader * event.reader
            + weights.interest * event.interest
            + weights.novelty * event.novelty
        ) / MAX_RATING
        if _is_fresh(event, now_ms) and event.basis not in UNCONFIRMED_BASES:
            if event.world == 3 and event.novelty >= 1:
                base = max(base, TOP_FLOOR)
            elif event.world >= 2 and event.novelty >= 2:
                base = max(base, WORLD_FLOOR)
    base += min(PUBLISHER_BONUS_MAX, PUBLISHER_BONUS * max(0, event.publishers - 1))
    return base + (FOLLOW_BONUS if event.followed else 0.0)


def _is_hot(event: DeskEvent, weights: RankingWeights, now_ms: int) -> bool:
    """Big enough news that repeated coverage of its theme does not push it down."""
    if not _is_fresh(event, now_ms) or event.basis in UNCONFIRMED_BASES or event.novelty < 2:
        return False
    return (
        event.world == 3
        or (event.reader == 3 and weights.reader > 0)
        or (event.world >= 2 and event.publishers >= HOT_PUBLISHERS)
    )


def _age_factor(event: DeskEvent, now_ms: int) -> float:
    age = now_ms - event.newest_ms
    return next((factor for hours, factor in AGE_FACTORS if age <= hours * HOUR_MS), AGE_FACTORS[-1][1])


def _basis_factor(event: DeskEvent) -> float:
    if event.basis == "claim" and event.publishers >= CONFIRMED_CLAIM_PUBLISHERS:
        return BASIS_FACTORS["fact"]
    return BASIS_FACTORS[event.basis]


def _theme_key(event: DeskEvent) -> str:
    return event.theme.strip().casefold()


def _place(event: DeskEvent, base: float, hot: bool, earlier: int, now_ms: int) -> Placed:
    """Score one event, given how many events of its theme are already ranked above it."""
    decay = 1.0 if hot else THEME_DECAY[min(earlier, len(THEME_DECAY) - 1)]
    factor = _age_factor(event, now_ms) * _basis_factor(event) * decay
    if event.basis not in UNCONFIRMED_BASES:
        factor = max(factor, MIN_TOTAL_FACTOR)
    return Placed(event=event, base=base, factor=factor, score=base * factor, hot=hot)


def _order_key(placed: Placed) -> tuple[float, int, int, int]:
    event = placed.event
    return (placed.score, event.publishers, event.newest_ms, -event.lead_id)


def rank(events: Iterable[DeskEvent], weights: RankingWeights, *, now_ms: int) -> list[Placed]:
    """Order events from high to low, discounting each further event of a theme already shown.

    Pass the result of ``effective_weights``.
    """
    waiting = [(event, _base_score(event, weights, now_ms), _is_hot(event, weights, now_ms)) for event in events]
    seen: Counter[str] = Counter()
    ranked: list[Placed] = []
    while waiting:
        options = [_place(event, base, hot, seen[_theme_key(event)], now_ms) for event, base, hot in waiting]
        index = max(range(len(options)), key=lambda i: _order_key(options[i]))
        ranked.append(options[index])
        theme = _theme_key(options[index].event)
        if theme:  # events without a theme never count against each other
            seen[theme] += 1
        del waiting[index]
    return ranked


def _take(candidates: Sequence[Placed], used: Counter[str], room: int) -> list[Placed]:
    """Take up to ``room`` events in order, keeping each topic within the user's own cap."""
    taken: list[Placed] = []
    for placed in candidates:
        if len(taken) >= room:
            break
        topic = placed.event.topic
        if used[topic] >= topic_cap(topic, NO_TOPIC_CAP):
            continue
        used[topic] += 1
        taken.append(placed)
    return taken


def morning_pick(placed: Sequence[Placed]) -> list[Placed]:
    """Return the morning brief's events; a quiet day gives a short list."""
    return _take([p for p in placed if p.score >= MORNING_LINE], Counter(), MORNING_MAX)


def evening_pick(
    placed: Sequence[Placed], *, force_brief: Collection[int]
) -> tuple[list[Placed], list[Placed]]:
    """Split the evening digest into deep stories and briefs.

    Muted events and the lead ids in ``force_brief`` are never deep.
    """
    used: Counter[str] = Counter()
    eligible = [p for p in placed if not p.event.muted and p.event.lead_id not in force_brief]
    strong = [p for p in eligible if p.score >= (EVENING_DEEP_HOT_LINE if p.hot else EVENING_DEEP_LINE)]
    deep = _take(strong, used, EVENING_DEEP_MAX)
    if len(deep) == EVENING_DEEP_MAX:
        extra = [p for p in strong if p.hot and p not in deep]
        deep += _take(extra, used, EVENING_DEEP_HOT_MAX - len(deep))
    if len(deep) < EVENING_DEEP_MIN:
        spare = [p for p in eligible if p.score >= EVENING_DEEP_FILL_LINE and p not in deep]
        deep += _take(spare, used, EVENING_DEEP_MIN - len(deep))
    rest = [p for p in placed if p.score >= EVENING_BRIEF_LINE and p not in deep]
    briefs = _take(rest, used, EVENING_TOTAL_MAX - len(deep))
    return sorted(deep, key=_order_key, reverse=True), briefs
