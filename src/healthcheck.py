"""Docker container healthcheck probing local heartbeat and /api/v1/health (L5)."""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path

DEFAULT_HEARTBEAT_PATH = "/tmp/intel_hub.heartbeat"
DEFAULT_API_PORT = 8100


def write_heartbeat(
    path: Path,
    timestamp_sec: float | None = None,
    *,
    components: Mapping[str, Mapping[str, float]] | None = None,
) -> None:
    """Persist fresh heartbeat timestamp atomically for Docker healthcheck."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = time.time() if timestamp_sec is None else timestamp_sec
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps({"ts": ts, "components": components or {}}), encoding="utf-8")
    tmp_path.replace(path)


def _stale_component(components: object, now: float) -> str | None:
    """Return a description of the first component silent for longer than it is allowed to be."""
    if not isinstance(components, dict):
        return None
    for name, state in components.items():
        silence = now - float(state["ts"])
        limit = float(state["max_silence_sec"])
        if silence > limit:
            return f"component '{name}' stale ({silence:.1f}s > {limit:.1f}s)"
    return None


def check_heartbeat(
    path: Path,
    *,
    max_age_sec: float = 180.0,
    now_sec: float | None = None,
) -> tuple[bool, str]:
    """Verify heartbeat file exists and was updated within max_age_sec."""
    if not path.exists():
        return False, f"heartbeat missing: {path}"
    now = time.time() if now_sec is None else now_sec
    stale: str | None = None
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if raw.startswith("{"):
            data = json.loads(raw)
            ts = float(data["ts"])
            stale = _stale_component(data.get("components"), now)
        else:
            ts = path.stat().st_mtime
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return False, f"heartbeat unreadable: {exc}"

    age = now - ts
    if age > max_age_sec:
        return False, f"heartbeat stale ({age:.1f}s > {max_age_sec:.1f}s)"
    if stale is not None:
        return False, stale
    return True, "ok"


def check_api_health(url: str, *, timeout_sec: float = 4.0) -> tuple[bool, str]:
    """Probe local /api/v1/health endpoint using stdlib urllib without proxy interference."""
    req = urllib.request.Request(url, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            if resp.status != 200:
                return False, f"unexpected health status: {resp.status}"
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        return False, f"health endpoint unreachable: {exc}"

    if payload.get("status") != "ok" or payload.get("db_ok") is not True:
        return False, f"unhealthy payload: status={payload.get('status')} db_ok={payload.get('db_ok')}"
    return True, "ok"


def run_healthcheck(
    heartbeat_path: Path | None = None,
    api_url: str | None = None,
    *,
    max_age_sec: float = 180.0,
    timeout_sec: float = 4.0,
) -> int:
    """Run heartbeat + API liveness probes; return 0 if healthy else 1."""
    hb_path = heartbeat_path or Path(os.environ.get("INTEL_HEARTBEAT_PATH", DEFAULT_HEARTBEAT_PATH))
    port = os.environ.get("INTEL_API_PORT", str(DEFAULT_API_PORT))
    health_url = api_url or f"http://127.0.0.1:{port}/api/v1/health"

    hb_ok, hb_msg = check_heartbeat(hb_path, max_age_sec=max_age_sec)
    if not hb_ok:
        print(f"healthcheck failed: {hb_msg}", file=sys.stderr)
        return 1

    api_ok, api_msg = check_api_health(health_url, timeout_sec=timeout_sec)
    if not api_ok:
        print(f"healthcheck failed: {api_msg}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(run_healthcheck())
