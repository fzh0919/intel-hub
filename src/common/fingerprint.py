"""Recognize the same article republished elsewhere, without a model (L0)."""

from __future__ import annotations

from hashlib import blake2b

from src.common.text_norm import normalize_for_hash

MIN_CHARS = 400
_MAX_CHARS = 20_000
_SHINGLE = 8
_BITS = 64
# Reprints add headers and footers, so candidates are chosen loosely and confirmed by overlap.
_CANDIDATE_DISTANCE = 12
_MIN_OVERLAP = 0.7


def _shingles(text: str) -> set[str]:
    body = "".join(normalize_for_hash(text)[:_MAX_CHARS].split())
    return {body[start : start + _SHINGLE] for start in range(0, max(0, len(body) - _SHINGLE + 1))}


def simhash(text: str) -> int | None:
    """Return a signed 64-bit fingerprint; similar texts differ in few bits. None for short texts."""
    if len(text) < MIN_CHARS:
        return None
    totals = [0] * _BITS
    for shingle in _shingles(text):
        value = int.from_bytes(blake2b(shingle.encode(), digest_size=8).digest())
        for bit in range(_BITS):
            totals[bit] += 1 if value >> bit & 1 else -1
    unsigned = sum(1 << bit for bit in range(_BITS) if totals[bit] > 0)
    return unsigned - (1 << _BITS) if unsigned >> (_BITS - 1) else unsigned


def may_match(first: int, second: int) -> bool:
    """Cheap test whether two fingerprints are close enough to compare the texts."""
    return ((first ^ second) & ((1 << _BITS) - 1)).bit_count() <= _CANDIDATE_DISTANCE


def is_reprint(first: str, second: str) -> bool:
    """True when most of the shorter text occurs in the other and their lengths are comparable."""
    left, right = _shingles(first), _shingles(second)
    small, large = sorted((left, right), key=len)
    if not small or len(large) > 2 * len(small):
        return False
    return len(small & large) / len(small) >= _MIN_OVERLAP
