"""The configured briefing topics, shared by every layer (L0).

``ACTIVE_TOPICS`` and the label maps are live views: they always show the topics set by the last
``configure_topics`` call, so modules may import them once and still follow the configuration.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Annotated, overload

from pydantic import AfterValidator, BaseModel, Field, field_validator

MAX_TOPICS = 8
# Items that fit nowhere else land here, so this key must always be configured.
TOPIC_FALLBACK = "headlines"


class TopicConfig(BaseModel):
    """One briefing section: its stable key, its labels, and what belongs in it."""

    key: str
    label_zh: str = Field(..., min_length=1, max_length=20)
    label_en: str = Field(..., min_length=1, max_length=40)
    scope: str = Field(..., min_length=2, max_length=200)
    max_stories: int | None = Field(default=None, ge=1, le=12)

    @field_validator("key")
    @classmethod
    def _check_key(cls, value: str) -> str:
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,23}", value):
            raise ValueError("topic key must be 2-24 characters: lowercase letters, digits, underscore")
        return value


DEFAULT_TOPICS: tuple[TopicConfig, ...] = (
    TopicConfig(key="headlines", label_zh="全球头条", label_en="Global Headlines", scope="headlines"),
    TopicConfig(
        key="politics", label_zh="美英欧中政治", label_en="US·UK·EU·China Politics",
        scope="US-UK-EU-China politics"),
    TopicConfig(key="finance", label_zh="金融与宏观", label_en="Finance & Macro", scope="finance"),
    TopicConfig(key="tech_ai", label_zh="AI 与互联网", label_en="AI & Tech", scope="AI-internet"),
)

_topics: dict[str, TopicConfig] = {topic.key: topic for topic in DEFAULT_TOPICS}


def check_topics(topics: Sequence[TopicConfig]) -> None:
    """Raise ``ValueError`` when a topic list cannot drive a briefing."""
    keys = [topic.key for topic in topics]
    if not 1 <= len(keys) <= MAX_TOPICS:
        raise ValueError(f"topics must list 1 to {MAX_TOPICS} entries")
    if len(set(keys)) != len(keys):
        raise ValueError("topic keys must be unique")
    if TOPIC_FALLBACK not in keys:
        raise ValueError(f"topics must include '{TOPIC_FALLBACK}': it collects items that fit nowhere else")


def configure_topics(topics: Sequence[TopicConfig]) -> None:
    """Replace the active topics for this process."""
    global _topics
    check_topics(topics)
    _topics = {topic.key: topic for topic in topics}


class _TopicKeys(Sequence[str]):
    @overload
    def __getitem__(self, index: int) -> str: ...
    @overload
    def __getitem__(self, index: slice) -> tuple[str, ...]: ...
    def __getitem__(self, index: int | slice) -> str | tuple[str, ...]:
        return tuple(_topics)[index]

    def __len__(self) -> int:
        return len(_topics)

    def __contains__(self, value: object) -> bool:
        return value in _topics

    def __repr__(self) -> str:
        return repr(tuple(_topics))


class _TopicLabels(Mapping[str, str]):
    def __init__(self, field: str) -> None:
        self._field = field

    def __getitem__(self, key: str) -> str:
        return str(getattr(_topics[key], self._field))

    def __iter__(self) -> Iterator[str]:
        return iter(_topics)

    def __len__(self) -> int:
        return len(_topics)


ACTIVE_TOPICS: Sequence[str] = _TopicKeys()
TOPIC_LABELS: Mapping[str, str] = _TopicLabels("label_zh")
TOPIC_LABELS_EN: Mapping[str, str] = _TopicLabels("label_en")


def _require_active(value: str) -> str:
    if value not in _topics:
        raise ValueError(f"unknown topic; expected one of: {', '.join(_topics)}")
    return value


TopicType = Annotated[str, AfterValidator(_require_active)]


def topics_enum() -> str:
    """Return the topic keys as ``a|b|c`` for a prompt schema."""
    return "|".join(_topics)


def topic_priority() -> tuple[str, ...]:
    """Return topics by how specific they are: an event in two topics goes to the first one."""
    return (*(key for key in _topics if key != TOPIC_FALLBACK), TOPIC_FALLBACK)


def topic_cap(topic: str, default: int) -> int:
    """Return how many stories a topic may hold, given the briefing's own limit."""
    configured = _topics[topic].max_stories if topic in _topics else None
    return default if configured is None else min(default, configured)


def hub_scope() -> str:
    """Describe what the hub covers, for the opening line of a prompt."""
    return " / ".join(topic.scope for topic in _topics.values())


def topic_guide() -> str:
    """Explain each topic key to the model; empty for the built-in topics, whose keys speak for themselves."""
    if tuple(_topics.values()) == DEFAULT_TOPICS:
        return ""
    return "Topics: " + "; ".join(f"{topic.key} = {topic.scope}" for topic in _topics.values()) + ". "
