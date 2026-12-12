"""Secret redaction utilities for logs, alerts, and error payloads."""

from __future__ import annotations

import re
from typing import Iterable

_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-~+/=]{8,}", re.IGNORECASE)
_QUERY_SECRET_RE = re.compile(
    r"([?&](?:api_key|apikey|token|key|secret|password)=)[^&\s]+",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"((?:api_key|bot_token|ingest_token|read_token|ops_notify_token|authorization)\s*[:=]\s*['\"]?)[^\s,'\";]+",
    re.IGNORECASE,
)
_TG_BOT_URL_RE = re.compile(r"(https?://api\.telegram\.org/bot)[^/\s]+", re.IGNORECASE)


def redact_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Mask known secrets, Bearer tokens, Telegram bot URLs, and key query params."""
    if not text:
        return text
    masked = text
    for secret in secrets:
        if secret and len(secret) >= 6:
            masked = masked.replace(secret, "[REDACTED]")
    masked = _TG_BOT_URL_RE.sub(r"\1[REDACTED]", masked)
    masked = _BEARER_RE.sub(r"\1[REDACTED]", masked)
    masked = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", masked)
    masked = _KV_SECRET_RE.sub(r"\1[REDACTED]", masked)
    return masked
