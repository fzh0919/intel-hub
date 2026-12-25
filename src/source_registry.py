"""Sources from the config file plus what the operator changed in the chat (L5)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import ValidationError

from src.config import SourceConfig

logger = logging.getLogger(__name__)

_KEY = "source_changes"


class StateStore(Protocol):
    """Small persistent key/value store."""

    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str) -> None: ...


@dataclass(frozen=True, slots=True)
class ManagedSource:
    """A source and whether it was added in the chat."""

    config: SourceConfig
    added: bool


class SourceRegistry:
    """Applies saved on/off switches and added sources; config.yaml itself is never rewritten."""

    def __init__(
        self, configured: Sequence[SourceConfig], state: StateStore, apply: Callable[[list[SourceConfig]], None]
    ) -> None:
        self._configured = list(configured)
        self._state = state
        self._apply = apply
        self._switches: dict[str, bool] = {}
        self._added: dict[str, SourceConfig] = {}

    async def load(self) -> None:
        """Read saved changes and hand the resulting sources to the collectors."""
        saved: dict[str, Any] = json.loads(await self._state.get(_KEY) or "{}")
        self._switches = {str(key): bool(value) for key, value in (saved.get("switches") or {}).items()}
        self._added = {}
        for raw in saved.get("added") or []:
            try:
                source = SourceConfig.model_validate(raw)
            except ValidationError as exc:
                logger.warning("Ignoring an added source that is no longer valid: %s", exc)
                continue
            self._added[source.source_id] = source
        self._publish()

    def list_all(self) -> list[ManagedSource]:
        """Return every source with its current switch position; the config file wins on equal ids."""
        merged = {source.source_id: ManagedSource(self._switched(source), True) for source in self._added.values()}
        merged |= {source.source_id: ManagedSource(self._switched(source), False) for source in self._configured}
        return list(merged.values())

    def get(self, source_id: str) -> ManagedSource | None:
        """Return one source by id."""
        return next((item for item in self.list_all() if item.config.source_id == source_id), None)

    async def set_enabled(self, source_id: str, enabled: bool) -> None:
        """Switch a source on or off; takes effect at the next collection."""
        self._switches[source_id] = enabled
        await self._save()

    async def add(self, source: SourceConfig) -> None:
        """Add a source, or replace an earlier one with the same id."""
        self._added[source.source_id] = source
        self._switches.pop(source.source_id, None)
        await self._save()

    async def remove(self, source_id: str) -> bool:
        """Remove a source that was added in the chat; what it collected stays in the archive."""
        if self._added.pop(source_id, None) is None:
            return False
        self._switches.pop(source_id, None)
        await self._save()
        return True

    def _switched(self, source: SourceConfig) -> SourceConfig:
        enabled = self._switches.get(source.source_id, source.enabled)
        return source if enabled == source.enabled else source.model_copy(update={"enabled": enabled})

    async def _save(self) -> None:
        saved = {
            "switches": self._switches,
            "added": [source.model_dump(exclude_defaults=True) for source in self._added.values()],
        }
        await self._state.set(_KEY, json.dumps(saved, ensure_ascii=False))
        self._publish()

    def _publish(self) -> None:
        self._apply([item.config for item in self.list_all()])
