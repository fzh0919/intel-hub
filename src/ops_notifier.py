"""ops-notify webhook client with cooldown suppression and secret redaction (L5)."""

from __future__ import annotations

import logging
import time
from typing import Any, Iterable, Literal

import httpx

from src.redaction import redact_text

logger = logging.getLogger(__name__)

Severity = Literal["INFO", "WARN", "CRITICAL"]


async def alert_brief_fallback(ops: Any | None, res: dict[str, Any]) -> None:
    """WARN via ops-notify when >50% of evening briefs fell back (shared by scheduler and bot)."""
    stats = res.get("enrichment_stats")
    if ops is None or not isinstance(stats, dict):
        return
    total, fallback = stats.get("brief_total"), stats.get("brief_fallback_total")
    if isinstance(total, int) and isinstance(fallback, int) and total and fallback / total > 0.5:
        await ops.send(
            f"Evening digest {res.get('uk_date')} brief fallback {fallback}/{total} (>50%)",
            severity="WARN",
            alert_key=f"brief_fallback_{res.get('uk_date')}",
        )


class OpsNotifier:
    """Outbound async client for an ops-notify style /alert webhook; no-op when unconfigured."""

    def __init__(
        self,
        notify_url: str = "",
        notify_token: str = "",
        *,
        service_name: str = "intel-hub",
        secrets: Iterable[str] = (),
        timeout_sec: float = 5.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._url = notify_url.strip()
        self._token = notify_token.strip()
        self._service = service_name
        self._secrets = tuple(secrets)
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout_sec, follow_redirects=False)
        self._cooldowns: dict[str, float] = {}

    def _is_cooled_down(self, alert_key: str | None, cooldown_sec: int, now: float) -> bool:
        if not alert_key or cooldown_sec <= 0:
            return False
        last = self._cooldowns.get(alert_key)
        return last is not None and (now - last) < cooldown_sec

    def _record_sent(self, alert_key: str | None, now: float) -> None:
        if not alert_key:
            return
        if len(self._cooldowns) >= 512:
            oldest_key = min(self._cooldowns, key=self._cooldowns.__getitem__)
            self._cooldowns.pop(oldest_key, None)
        self._cooldowns[alert_key] = now

    async def send(
        self,
        message: str,
        *,
        severity: Severity = "WARN",
        alert_key: str | None = None,
        title: str | None = None,
        cooldown_sec: int = 1800,
    ) -> bool:
        """Send an alert to ops-notify; return True if delivered, False if skipped or failed."""
        if not self._url:
            return False

        now = time.monotonic()
        if self._is_cooled_down(alert_key, cooldown_sec, now):
            return False

        safe_message = redact_text(message, self._secrets)[:2000]
        payload: dict[str, object] = {
            "service": self._service,
            "severity": severity,
            "message": safe_message,
            "cooldown_sec": cooldown_sec,
        }
        if alert_key:
            payload["alert_key"] = alert_key[:120]
        if title:
            payload["title"] = redact_text(title, self._secrets)[:200]

        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        try:
            response = await self._client.post(self._url, json=payload, headers=headers)
            response.raise_for_status()
            self._record_sent(alert_key, now)
            return True
        except Exception as exc:
            logger.warning("ops-notify send failed: %s", redact_text(str(exc), self._secrets))
            return False

    async def close(self) -> None:
        """Close owned httpx.AsyncClient on shutdown."""
        if self._owns_client:
            await self._client.aclose()
