"""Parse references to a briefing item, such as 'E6' or '12-18 晚 E6' (L0)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from src.common.date_window import find_date_window

_REF_RE = re.compile(
    r"^\s*#?(?P<when>[^\n]{0,20}?)[\s:：·]*(?<![A-Za-z0-9])(?P<code>[EM]\d{1,3})(?=$|[\s,，:：?？])[\s,，:：]*(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)
_EDITION_RE = re.compile(r"早报|晨报|晚报|早|晨|晚(?!上)|(?<![a-z])[ap]m(?![a-z])", re.IGNORECASE)
_SHORT_DATE_RE = re.compile(r"^(\d{1,2})[-/.](\d{1,2})$")
_ISO_DATE_RE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
_STORY_HEADING_RE = re.compile(r"[早晚]报 (\d{4}-\d{2}-\d{2}) · ([EM]\d{1,3})(?!\d)")
_CHIP_RE = re.compile(r"^(?:芯片|处理器|机型|款|版|chip|max|pro|ultra|mac|ipad)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class StoryRef:
    """A briefing item, optionally tied to one day, and what is asked about it."""

    code: str
    date: str | None
    question: str


def _parse_day(when: str, now_ms: int) -> str | None:
    text = when.strip(" -:：·的")
    for name in ("昨", "今"):
        text = text.replace(f"{name}晚", f"{name}天").replace(f"{name}早", f"{name}天")
    text = _EDITION_RE.sub("", text).strip(" -:：·的")
    short = _SHORT_DATE_RE.match(text)
    if short:
        text = f"{short.group(1)}月{short.group(2)}日"
    window, rest = find_date_window(text, now_ms)
    if window is None or rest or window.first_day != window.last_day:
        return None
    return window.first_day.isoformat()


def parse_story_ref(text: str, now_ms: int) -> StoryRef | None:
    """Return the item a message starts with, or None when it is an ordinary question."""
    match = _REF_RE.match(text)
    if not match or _CHIP_RE.match(match.group("rest")):
        return None
    when = _EDITION_RE.sub("", match.group("when")).strip(" -:：·的")
    day = _parse_day(match.group("when"), now_ms) if when else None
    if when and day is None:
        return None
    return StoryRef(match.group("code").upper(), day, match.group("rest").strip())


def resolve_reply(text: str, replied_to: str, now_ms: int) -> str:
    """Tie a reply to the briefing item, or to the issue date, of the message it answers."""
    ref = parse_story_ref(text, now_ms)
    if ref is None:
        heading = _STORY_HEADING_RE.search(replied_to)
        return f"{heading.group(1)} {heading.group(2)} {text}" if heading else text
    day = _ISO_DATE_RE.search(replied_to)
    if ref.date is None and day:
        return f"{day.group(0)} {ref.code} {ref.question}".strip()
    return text
