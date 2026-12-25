"""Turn a follow-up such as '那对股价呢？' into a question that can be searched on its own (L4)."""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Sequence

from pydantic import BaseModel, Field

from src.common.text_norm import scrub_untrusted_tags, wrap_untrusted
from src.engine.rate_limiter import QuotaExceededError, RateLimitCooldownError
from src.pipeline.llm_client import LLMClient, SchemaValidationError, TransientLLMError
from src.pipeline.prompts import _system_guard

logger = logging.getLogger(__name__)

_MAX_TURNS = 6
_QUESTION_CHARS = 300
_ANSWER_CHARS = 700


class StandaloneQuestion(BaseModel):
    """A question that makes sense without the conversation."""

    question: str = Field(..., min_length=1, max_length=400)


def _build_prompts(question: str, history: Sequence[tuple[str, str]]) -> tuple[str, str]:
    nonce = secrets.token_hex(6)
    turns = [
        {
            "question": scrub_untrusted_tags(asked[:_QUESTION_CHARS]),
            "answer": scrub_untrusted_tags(answered[:_ANSWER_CHARS]),
        }
        for asked, answered in history[-_MAX_TURNS:]
    ]
    wrapped, _ = wrap_untrusted(json.dumps(turns, ensure_ascii=False), nonce=nonce)
    system = _system_guard(nonce, '{"question": str(<=300)}')
    user = (
        "Rewrite the user's new message as one question that can be understood without the conversation. "
        "Replace pronouns and omitted subjects with the names they refer to, keep every date and keep the language. "
        "If it already stands on its own or starts a new subject, return it unchanged. Do not answer it.\n"
        f"New message: {scrub_untrusted_tags(question)}\n\nConversation, oldest first:\n{wrapped}"
    )
    return system, user


async def standalone_question(
    llm_client: LLMClient, question: str, history: Sequence[tuple[str, str]]
) -> str:
    """Resolve references to earlier turns; the original question is used when that fails."""
    system, user = _build_prompts(question, history)
    try:
        result = await llm_client.complete_json(
            stage="qa", system_prompt=system, user_prompt=user,
            schema_cls=StandaloneQuestion, max_tokens=4096,
        )
    except (QuotaExceededError, RateLimitCooldownError, TransientLLMError, SchemaValidationError) as exc:
        logger.warning("Follow-up could not be rewritten; searching for it as written: %s", exc)
        return question
    return result.question.strip() or question
