"""Deterministic entity normalization and Yahoo ticker alignment (L3)."""

from __future__ import annotations

import re

from src.common.schemas import TOPIC_FALLBACK, EntityExtraction, NormalizedEntity
from src.config import AliasEntry

_AMBIGUOUS_TICKER_WORDS = frozenset({
    "apple",
    "arm",
    "meta",
    "square",
    "block",
    "target",
    "shell",
    "visa",
})
_LON_PREFIX_RE = re.compile(r"^(?:LON|LSE)\s*:\s*([A-Za-z0-9.-]+)$", re.IGNORECASE)
_NON_ID_CHARS_RE = re.compile(r"[^A-Z0-9._-]+")


def normalize_ticker(raw: str) -> str:
    """Normalize '$NVDA' / 'LON:BARC' into Yahoo-style ticker canonical IDs."""
    cleaned = raw.strip().lstrip("$")
    lon_match = _LON_PREFIX_RE.match(cleaned)
    if lon_match:
        sym = lon_match.group(1).upper()
        return sym if sym.endswith(".L") else f"{sym}.L"
    return cleaned.upper()


_normalize_ticker = normalize_ticker


def _normalize_generic_id(raw: str) -> str:
    cleaned = raw.strip()
    ascii_upper = _NON_ID_CHARS_RE.sub("_", cleaned.upper()).strip("_")
    return ascii_upper if ascii_upper else cleaned


class EntityNormalizer:
    """Maps LLM entity candidates to canonical IDs using O(1) config.yaml aliases."""

    def __init__(self, alias_lookup: dict[str, AliasEntry] | None = None) -> None:
        self.alias_lookup: dict[str, AliasEntry] = {
            k.strip().lower(): v for k, v in (alias_lookup or {}).items() if k.strip()
        }

    def resolve_canonical_id(self, identifier: str) -> str:
        """Resolve an entity name or alias (from API/bot query) to canonical_id."""
        cleaned = identifier.strip()
        if not cleaned:
            return ""
        alias_hit = self.alias_lookup.get(cleaned.lower())
        if alias_hit is not None:
            return alias_hit.canonical_id.upper()
        return _normalize_ticker(cleaned)

    def normalize(
        self,
        candidates: list[EntityExtraction],
        topic: str = TOPIC_FALLBACK,
    ) -> list[NormalizedEntity]:
        """Normalize and deduplicate candidate entities for persistence in item_entities."""
        deduped: dict[tuple[str, str], NormalizedEntity] = {}
        for cand in candidates:
            resolved = self._normalize_one(cand, topic=topic)
            if resolved is None:
                continue
            key = (resolved.entity_type, resolved.canonical_id)
            prev = deduped.get(key)
            if prev is None or self._should_replace(prev, resolved):
                deduped[key] = resolved
        return list(deduped.values())

    def format_entities_text(self, entities: list[NormalizedEntity]) -> str:
        """Format normalized entities into space-separated searchable text for intel_fts."""
        tokens: list[str] = []
        for ent in entities:
            for val in (ent.canonical_id, ent.display_name):
                cleaned = val.strip()
                if cleaned and cleaned not in tokens:
                    tokens.append(cleaned)
        return " ".join(tokens)

    def _normalize_one(self, cand: EntityExtraction, *, topic: str) -> NormalizedEntity | None:
        raw_name = cand.name.strip()
        if not raw_name:
            return None

        alias_entry = self._lookup_alias(cand)
        if alias_entry is not None and not self._is_ambiguous_block(cand, alias_entry, topic):
            return NormalizedEntity(
                entity_type=alias_entry.entity_type,
                canonical_id=alias_entry.canonical_id,
                display_name=alias_entry.display_name,
                sentiment=cand.sentiment,
                confidence=cand.confidence,
            )

        raw_id = (cand.canonical_hint or raw_name).strip()
        if cand.entity_type == "TICKER":
            canonical_id = _normalize_ticker(raw_id)
        else:
            canonical_id = _normalize_generic_id(raw_id)
        if not canonical_id:
            return None
        return NormalizedEntity(
            entity_type=cand.entity_type,
            canonical_id=canonical_id,
            display_name=raw_name,
            sentiment=cand.sentiment,
            confidence=cand.confidence,
        )

    def _lookup_alias(self, cand: EntityExtraction) -> AliasEntry | None:
        hit = self.alias_lookup.get(cand.name.strip().lower())
        if hit is not None:
            return hit
        if cand.canonical_hint:
            return self.alias_lookup.get(cand.canonical_hint.strip().lower())
        return None

    def _is_ambiguous_block(self, cand: EntityExtraction, alias: AliasEntry, topic: str) -> bool:
        if alias.entity_type != "TICKER":
            return False
        if cand.name.strip().lower() not in _AMBIGUOUS_TICKER_WORDS:
            return False
        return cand.entity_type == "TECH" or topic in {"headlines", "politics"}

    @staticmethod
    def _should_replace(prev: NormalizedEntity, nxt: NormalizedEntity) -> bool:
        if nxt.confidence != prev.confidence:
            return nxt.confidence > prev.confidence
        return prev.sentiment == "NEUTRAL" and nxt.sentiment != "NEUTRAL"
