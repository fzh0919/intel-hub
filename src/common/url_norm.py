"""Deterministic 0-token URL canonicalization and hashing (L0)."""

from __future__ import annotations

import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

_TRACKING_EXACT = frozenset({
    "fbclid",
    "gclid",
    "dclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "ref",
    "ref_src",
    "ref_url",
    "si",
    "feature",
    "igshid",
    "spm",
    "source",
    "mkt_tok",
    "_hsenc",
    "_hsmi",
})

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_REDDIT_POST_RE = re.compile(r"^(?:/r/[^/]+)?/comments/([A-Za-z0-9]+)(?:/|$)")
_YT_PATH_RE = re.compile(r"^/(?:shorts|live|embed|v)/([A-Za-z0-9_-]{11})(?:/|$)")


def sha256_hex(value: str) -> str:
    """Return lowercase SHA-256 hex digest of UTF-8 text."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _normalize_host(host: str) -> str:
    lowered = host.strip().lower().rstrip(".")
    for prefix in ("www.", "m.", "mobile.", "old.", "new.", "np."):
        if lowered.startswith(prefix) and len(lowered) > len(prefix) + 3:
            lowered = lowered[len(prefix) :]
            break
    return lowered


def _extract_youtube_id(host: str, path: str, query_items: list[tuple[str, str]]) -> str | None:
    if host == "youtu.be":
        candidate = path.lstrip("/").split("/", 1)[0]
        return candidate if _YT_ID_RE.match(candidate) else None
    if host in {"youtube.com", "music.youtube.com", "youtube-nocookie.com"}:
        if path == "/watch":
            for k, v in query_items:
                if k == "v" and _YT_ID_RE.match(v):
                    return v
        match = _YT_PATH_RE.match(path)
        if match:
            return match.group(1)
    return None


def canonicalize_url(raw_url: str | None) -> str | None:
    """Normalize HTTP/HTTPS URL into a deterministic canonical identifier."""
    if not raw_url or not raw_url.strip():
        return None
    cleaned = raw_url.strip()
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None

    host = _normalize_host(parsed.hostname)
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    query_items = parse_qsl(parsed.query, keep_blank_values=False)

    yt_id = _extract_youtube_id(host, path, query_items)
    if yt_id:
        return f"youtube:video:{yt_id}"

    if host in {"reddit.com", "redd.it"}:
        if host == "redd.it":
            pid = path.lstrip("/").split("/", 1)[0]
            if pid:
                return f"reddit:post:{pid}"
        match = _REDDIT_POST_RE.match(path)
        if match:
            return f"reddit:post:{match.group(1)}"

    if host == "news.ycombinator.com" and path == "/item":
        for k, v in query_items:
            if k == "id" and v.isdigit():
                return f"hn:item:{v}"

    kept_params = sorted(
        (k, v)
        for k, v in query_items
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_EXACT
    )
    query_str = urlencode(kept_params, doseq=True)
    port_suffix = ""
    if parsed.port and not ((scheme == "http" and parsed.port == 80) or (scheme == "https" and parsed.port == 443)):
        port_suffix = f":{parsed.port}"
    return f"{host}{port_suffix}{path}" + (f"?{query_str}" if query_str else "")


def hash_canonical_url(raw_url: str | None) -> str | None:
    """Return SHA-256 hex of canonicalized URL, or None if invalid/absent."""
    canonical = canonicalize_url(raw_url)
    return sha256_hex(canonical) if canonical else None
