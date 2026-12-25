"""What the configured upstream accepts, learned from its HTTP 400 answers (L4)."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_MAX_TOKENS_FALLBACK_STEPS = (16384, 8192, 4096, 2048)
_MAX_TOKENS_NAMES = ("max_tokens", "max tokens", "max_completion_tokens")
_LIMIT_WORDS = ("too large", "exceed", "limit", "maximum", "unsupported")
_UNSUPPORTED_WORDS = ("support", "unknown", "unrecognized", "invalid", "not permitted", "extra")
_IMAGE_TOKENS = 1000


def estimate_tokens(content: str | list[dict[str, Any]]) -> int:
    """Approximate a token count for upstreams that do not report usage."""
    if isinstance(content, list):
        return sum(
            estimate_tokens(str(part.get("text") or "")) if part.get("type") == "text" else _IMAGE_TOKENS
            for part in content
        )
    ascii_chars = sum(1 for ch in content if ch.isascii())
    return ascii_chars // 4 + (len(content) - ascii_chars) * 2 // 3


def extract_tokens(body: dict[str, Any], payload: dict[str, Any]) -> tuple[int, int, int]:
    """Return (prompt, cached, output) tokens, estimated from the text when usage is missing."""
    usage = body.get("usage") or {}
    details = usage.get("prompt_tokens_details") or {}
    prompt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    cached = int(details.get("cached_tokens") or usage.get("prompt_cache_hit_tokens") or 0)
    output = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    if prompt or output:
        return prompt, cached, output
    answer = (body.get("choices") or [{}])[0].get("message") or {}
    prompt = sum(estimate_tokens(message["content"]) for message in payload["messages"])
    return max(1, prompt), 0, estimate_tokens(str(answer.get("content") or ""))


class UpstreamCompat:
    """Drops or lowers parameters a model rejects, and remembers it for later calls."""

    def __init__(self) -> None:
        self._dropped: dict[str, set[str]] = {}
        self._max_tokens: dict[str, int] = {}

    def prepare(self, payload: dict[str, Any]) -> None:
        """Apply what earlier rejections taught us about this model."""
        model = payload["model"]
        for name in self._dropped.get(model, ()):
            payload.pop(name, None)
        cap = self._max_tokens.get(model)
        if cap is not None:
            payload["max_tokens"] = min(cap, int(payload["max_tokens"]))

    def adapt(self, payload: dict[str, Any], resp: httpx.Response, stage: str) -> bool:
        """Change the payload when a 400 names a parameter; False means retrying is pointless."""
        text = resp.text.lower()
        if "response_format" in payload and ("response_format" in text or "json_object" in text):
            # "messages must contain the word json" is about this prompt, not about the model.
            return self._drop(payload, "response_format", stage, remember=any(w in text for w in _UNSUPPORTED_WORDS))
        if "reasoning_effort" in payload and "reasoning" in text:
            return self._drop(payload, "reasoning_effort", stage, remember=True)
        if any(name in text for name in _MAX_TOKENS_NAMES) and any(word in text for word in _LIMIT_WORDS):
            return self._lower_max_tokens(payload, stage)
        return False

    def _drop(self, payload: dict[str, Any], name: str, stage: str, *, remember: bool) -> bool:
        logger.warning("Upstream rejected %s (%s); retrying without it", name, stage)
        payload.pop(name)
        if remember:
            self._dropped.setdefault(payload["model"], set()).add(name)
        return True

    def _lower_max_tokens(self, payload: dict[str, Any], stage: str) -> bool:
        current = int(payload["max_tokens"])
        smaller = next((step for step in _MAX_TOKENS_FALLBACK_STEPS if step < current), None)
        if smaller is None:
            return False
        logger.warning("Upstream rejected max_tokens=%s (%s); retrying with %s", current, stage, smaller)
        payload["max_tokens"] = smaller
        self._max_tokens[payload["model"]] = smaller
        return True


def compact_schema(schema: dict[str, Any], max_chars: int = 1500) -> str:
    """Serialize a JSON schema for a repair prompt."""
    return json.dumps(schema, ensure_ascii=False)[:max_chars]
