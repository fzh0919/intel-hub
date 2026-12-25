"""Pure-text normalization, hashing, and prompt-injection isolation helpers (L0)."""

from __future__ import annotations

import re
import secrets
import unicodedata

from src.common.url_norm import sha256_hex

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_WHITESPACE_RE = re.compile(r"\s+")
_MUTABLE_HEADER_RE = re.compile(r"^\[POST\s*\|[^\]]*\]\s*", re.IGNORECASE | re.MULTILINE)
_UNTRUSTED_TAG_RE = re.compile(r"</?\s*untrusted_content\b[^>]*>", re.IGNORECASE)

_FIRST_SENTENCE_RE = re.compile(r".*?[。！？!?](?=\D|$)")

_ANTIBOT_MARKERS = (
    "just a moment...",
    "enable javascript and cookies to continue",
    "checking your browser before accessing",
    "attention required! | cloudflare",
    "access denied |",
)


def strip_zero_width(text: str) -> str:
    """Normalize Unicode NFKC and strip invisible zero-width formatting characters."""
    return _ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", text))


def normalize_for_hash(text: str) -> str:
    """Canonicalize text body for deterministic 0-token content deduplication."""
    cleaned = strip_zero_width(text)
    cleaned = _MUTABLE_HEADER_RE.sub("", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip().lower()
    return cleaned


def is_antibot_or_too_short(text: str, min_chars: int = 100) -> bool:
    """Return True if text is too short or matches common anti-bot stub pages."""
    norm = normalize_for_hash(text)
    if len(norm) < min_chars:
        return True
    if len(norm) < 1200 and any(marker in norm for marker in _ANTIBOT_MARKERS):
        return True
    return False


def compute_content_hash(text: str, min_chars: int = 100) -> str | None:
    """Return SHA-256 content hash, or None when text is too short or an anti-bot stub."""
    if is_antibot_or_too_short(text, min_chars=min_chars):
        return None
    return sha256_hex(normalize_for_hash(text))


def scrub_untrusted_tags(text: str) -> str:
    """Neutralize literal <untrusted_content> tags to block delimiter breakout."""
    if not text:
        return ""
    return _UNTRUSTED_TAG_RE.sub("[TAG_STRIPPED]", text)


def wrap_untrusted(text: str, *, nonce: str | None = None) -> tuple[str, str]:
    """Strip literal delimiter tags and wrap untrusted text in a nonce-tagged block."""
    token = nonce or secrets.token_hex(6)
    safe = scrub_untrusted_tags(text)
    wrapped = f'<untrusted_content id="{token}">\n{safe}\n</untrusted_content>'
    return wrapped, token


def sample_triage_text(text: str, max_chars: int = 1800) -> str:
    """Select head + mid window for Stage 1 triage so intros do not hide core claims."""
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    head_len = int(max_chars * 0.61)  # ~1100 for 1800
    mid_len = max_chars - head_len  # ~700 for 1800
    mid_start = max(head_len, (len(cleaned) // 2) - (mid_len // 2))
    return f"{cleaned[:head_len].rstrip()}\n...\n{cleaned[mid_start : mid_start + mid_len].strip()}"


def truncate_head_mid_tail(text: str, max_chars: int = 100_000) -> str:
    """Deterministically cap oversized text preserving head (40%), mid (30%), tail (30%)."""
    if len(text) <= max_chars:
        return text
    head_len = int(max_chars * 0.40)
    mid_len = int(max_chars * 0.30)
    tail_len = max_chars - head_len - mid_len
    mid_start = max(head_len, (len(text) - mid_len) // 2)
    return (
        f"{text[:head_len].rstrip()}\n\n[...TRUNCATED...]\n\n"
        f"{text[mid_start : mid_start + mid_len].strip()}\n\n[...TRUNCATED...]\n\n"
        f"{text[-tail_len:].lstrip()}"
    )


def first_sentence(text: str, limit: int = 90) -> str:
    """Return the opening sentence of a text, cut at a comma when it is long."""
    line = text.strip().split("\n", 1)[0].strip()
    match = _FIRST_SENTENCE_RE.match(line)
    sentence = match[0] if match else line
    if len(sentence) <= limit:
        return sentence
    cut = max(sentence.rfind(mark, 0, limit) for mark in "，,；")
    return f"{sentence[: cut if cut > limit // 3 else limit - 1]}…"
