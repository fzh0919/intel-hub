"""One spelling per entity, shared by writes and lookups (L0)."""

from __future__ import annotations

import re
import unicodedata

_LONDON_PREFIX_RE = re.compile(r"^(?:LON|LSE)\s*:\s*([A-Za-z0-9.-]+)$", re.IGNORECASE)
_SEPARATOR_RE = re.compile(r"[^\w.\-^=+#]+")  # ^GSPC, BTC=X and C++ keep their symbols


def canonical_entity_id(raw: str) -> str:
    """Return the stored form of an entity id: '$nvda', 'LON:BARC', 'Federal Reserve', '腾讯 AI'."""
    cleaned = unicodedata.normalize("NFKC", raw).strip().lstrip("$").strip()
    london = _LONDON_PREFIX_RE.match(cleaned)
    if london:
        symbol = london.group(1).upper()
        return symbol if symbol.endswith(".L") else f"{symbol}.L"
    return _SEPARATOR_RE.sub("_", cleaned.upper()).strip("_")
