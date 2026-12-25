"""Conditional-GET validators that are only trusted once every item has been stored (L2)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

Validators = tuple[str | None, str | None]


class ValidatorStore(Protocol):
    """Persistence for (etag, last_modified) pairs, keyed by source and URL."""

    async def load_validators(self, source_id: str, url: str) -> Validators: ...

    async def save_validators(
        self, source_id: str, url: str, etag: str | None, last_modified: str | None
    ) -> None: ...


class FeedCache:
    """Stages new validators on fetch and publishes them on commit.

    Saving them at fetch time would turn a failed item into a lost one: the server
    answers 304 from then on and the item is never offered again.
    """

    def __init__(self, store: ValidatorStore | None = None) -> None:
        self._store = store
        self._known: dict[tuple[str, str], Validators] = {}
        self._staged: dict[str, tuple[str, Validators]] = {}

    async def _load(self, source_id: str, url: str) -> Validators:
        key = (source_id, url)
        if key not in self._known:
            self._known[key] = await self._store.load_validators(source_id, url) if self._store else (None, None)
        return self._known[key]

    async def request_headers(self, source_id: str, url: str) -> dict[str, str]:
        """Return conditional headers for a feed request."""
        self._staged.pop(source_id, None)
        etag, last_modified = await self._load(source_id, url)
        headers: dict[str, str] = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        return headers

    def stage(self, source_id: str, url: str, headers: Mapping[str, str]) -> None:
        """Hold the validators of a 200 response until its items are stored."""
        self._staged[source_id] = (url, (headers.get("etag"), headers.get("last-modified")))

    async def commit(self, source_id: str) -> None:
        """Trust the staged validators from now on."""
        staged = self._staged.pop(source_id, None)
        if staged is not None:
            await self._save(source_id, *staged)

    async def forget(self, source_id: str, url: str) -> None:
        """Force a full fetch next time, because some entries must be looked at again."""
        self._staged.pop(source_id, None)
        if await self._load(source_id, url) != (None, None):
            await self._save(source_id, url, (None, None))

    async def _save(self, source_id: str, url: str, validators: Validators) -> None:
        if self._known.get((source_id, url)) == validators:
            return
        self._known[(source_id, url)] = validators
        if self._store is not None:
            await self._store.save_validators(source_id, url, *validators)
