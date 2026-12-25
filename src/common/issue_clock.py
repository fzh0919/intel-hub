"""When each briefing is due and how that moment is written, in the configured time zone (L0)."""

from __future__ import annotations

from dataclasses import dataclass

from src.common.time_utils import DEFAULT_TIME_ZONE, set_time_zone, time_zone_name


@dataclass(frozen=True)
class _Slots:
    morning: tuple[int, int] = (7, 15)
    evening: tuple[int, int] = (20, 0)


_slots = _Slots()


def configure_clock(
    time_zone: str = DEFAULT_TIME_ZONE, *, morning: tuple[int, int] = (7, 15), evening: tuple[int, int] = (20, 0)
) -> None:
    """Set the hub's time zone and briefing times for this process."""
    global _slots
    set_time_zone(time_zone)
    _slots = _Slots(morning=morning, evening=evening)


def zone_label() -> str:
    """Return a short place name for the configured zone, such as ``UK`` or ``Paris``."""
    name = time_zone_name()
    return "UK" if name == DEFAULT_TIME_ZONE else name.rsplit("/", 1)[-1].replace("_", " ")


def _slot(edition: str) -> tuple[int, int]:
    return _slots.morning if edition in {"morning", "am"} else _slots.evening


def issue_time(edition: str) -> str:
    """Return an edition's delivery time with its place, such as ``07:15 UK``."""
    hour, minute = _slot(edition)
    return f"{hour:02d}:{minute:02d} {zone_label()}"
