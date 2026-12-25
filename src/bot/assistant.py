"""Answer free-form questions and follow-ups (L5)."""

from __future__ import annotations

from typing import Any

from src.bot.conversation import Conversation
from src.bot.replies import Button, CommandPlan, RequestContext
from src.common.story_ref import parse_story_ref, resolve_reply
from src.common.time_utils import now_utc_ms
from src.pipeline.digest_synthesizer import strip_html_tags
from src.pipeline.qa_agent import STAGE_ARCHIVE, STAGE_WEB, answer_question
from src.pipeline.qa_followup import standalone_question


class Assistant:
    """Keeps the conversation and passes questions on with the context they need."""

    def __init__(
        self, *, llm_client: Any, query_service: Any, rate_limiter: Any, conversation: Conversation,
        web_search: Any = None, web_mode: str = "auto",
    ) -> None:
        self._llm_client = llm_client
        self._query_service = query_service
        self._rate_limiter = rate_limiter
        self._conversation = conversation
        self._web_search = web_search
        self._web_mode = web_mode

    async def _complete(self, text: str, context: RequestContext) -> str:
        """Add what a follow-up leaves out, from the message it replies to or the conversation."""
        now_ms = now_utc_ms()
        question = resolve_reply(text, context.replied_to, now_ms) if context.replied_to else text
        if not question or question.startswith("#") or parse_story_ref(question, now_ms) is not None:
            return question
        history = [("", context.replied_to)] if context.replied_to else await self._conversation.history()
        if not history:
            return question
        context.on_stage(STAGE_ARCHIVE)
        forced = question.startswith("!")
        complete = await standalone_question(self._llm_client, question.lstrip("!").strip(), history)
        return f"!{complete}" if forced else complete

    async def ask(self, text: str, context: RequestContext) -> CommandPlan:
        """Answer a question; replying to a message makes that message the subject."""
        return await self._answer(await self._complete(text, context), context)

    async def _answer(self, question: str, context: RequestContext) -> CommandPlan:
        stages: set[str] = set()

        def _on_stage(stage: str) -> None:
            stages.add(stage)
            context.on_stage(stage)

        answer, used_model = await answer_question(
            llm_client=self._llm_client,
            query_service=self._query_service,
            rate_limiter=self._rate_limiter,
            question=question,
            web_search=self._web_search,
            web_mode=self._web_mode,
            on_stage=_on_stage,
        )
        if not used_model:
            return CommandPlan([answer])
        question = question.lstrip("!").strip()
        turn_id = await self._conversation.add(question, strip_html_tags(answer))
        row = [Button("换个话题", "/new")]
        if STAGE_WEB not in stages and getattr(self._web_search, "enabled", False) and self._web_mode != "off":
            row.insert(0, Button("联网再查", f"/web {turn_id}"))
        return CommandPlan([answer], buttons=[row])

    async def ask_web(self, turn: str, context: RequestContext) -> CommandPlan:
        """Repeat a remembered question, this time with a web search."""
        question = await self._conversation.question(int(turn)) if turn.isdigit() else None
        if question is None:
            return CommandPlan(["这个问题已经不在记录里了，请重新发一次。"])
        return await self._answer(f"!{question}", context)

    async def start_over(self) -> CommandPlan:
        """Forget the context of earlier questions."""
        await self._conversation.clear()
        return CommandPlan(["好的，下一个问题不再参考前面的对话。"])
