"""Telegram Long Polling update dispatcher enforcing single-operator auth (L5)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from src.bot.commands import BOT_MENU, BotCommands
from src.bot.conversation import StateStore
from src.bot.replies import CommandPlan, RequestContext
from src.bot.telegram_client import TelegramClient, TelegramConflictError
from src.common.time_utils import now_utc_ms
from src.redaction import redact_text

logger = logging.getLogger(__name__)

_MAX_SLOW_REQUESTS = 2
_ACK_AFTER_SEC = 0.8
_TYPING_EVERY_SEC = 4.0
_MAX_POLL_WAIT_SEC = 30.0
_CANCEL_HINT = "…（/cancel 可停止）"
_LAST_UPDATE_KEY = "telegram_last_update"
# Telegram may restart its numbering after a quiet week, so an old saved position is not trusted.
_SAVED_UPDATE_MAX_AGE_MS = 6 * 86_400_000


@dataclass(slots=True)
class _Request:
    """A typed message, or a pressed button together with the message it sits below."""

    text: str
    context: RequestContext = field(default_factory=RequestContext)
    button_message_id: int | None = None


class BotHandler:
    """Authorizes updates, answers quick commands in order and runs slow ones side by side."""

    def __init__(
        self,
        *,
        telegram_client: TelegramClient,
        commands: BotCommands,
        allowed_chat_id: int,
        ops_notifier: Any = None,
        secrets: Iterable[str] = (),
        poll_interval_sec: float = 1.0,
        state: StateStore | None = None,
        on_alive: Callable[[], None] | None = None,
    ) -> None:
        self._tg = telegram_client
        self._commands = commands
        self._allowed_chat_id = int(allowed_chat_id)
        self._ops_notifier = ops_notifier
        self._secrets = tuple(secrets)
        self._poll_interval = max(0.1, float(poll_interval_sec))
        self._state = state
        self._on_alive = on_alive
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._offset: int | None = None
        self._slow_slots = asyncio.Semaphore(_MAX_SLOW_REQUESTS)
        self._slow_tasks: set[asyncio.Task[bool]] = set()

    def is_authorized(self, update: dict[str, Any]) -> bool:
        """Accept ONLY messages and button presses whose chat and sender both match TELEGRAM_CHAT_ID."""
        event = update.get("message") or update.get("callback_query")
        if not isinstance(event, dict):
            return False
        chat = (event.get("chat") or (event.get("message") or {}).get("chat")) or {}
        sender = event.get("from") or {}
        try:
            chat_id = int(chat["id"])
            from_id = int(sender["id"])
        except (KeyError, TypeError, ValueError):
            return False
        return chat_id == self._allowed_chat_id and from_id == self._allowed_chat_id

    async def _send_plan(self, plan: CommandPlan, *, button_message_id: int | None) -> bool:
        """Send a command plan, or update the message whose button asked for it."""
        if not plan.chunks and not plan.html_path:
            return True
        if plan.in_place and button_message_id is not None and len(plan.chunks) == 1:
            if await self._tg.edit_message(
                self._allowed_chat_id, button_message_id, plan.chunks[0], buttons=plan.buttons):
                return True
        return await self._tg.deliver_digest(
            self._allowed_chat_id, chunks=plan.chunks, html_path=plan.html_path,
            doc_filename=plan.doc_filename, buttons=plan.buttons)

    async def handle_update(self, update: dict[str, Any]) -> bool:
        """Process one Telegram update to completion; silently drop unauthorized updates."""
        request = self._read_request(update)
        if request is None:
            return False
        return await self._answer(request) if request.text else True

    def _read_request(self, update: dict[str, Any]) -> _Request | None:
        if not self.is_authorized(update):
            logger.warning("Dropped unauthorized Telegram update_id=%s", update.get("update_id"))
            return None
        press = update.get("callback_query")
        if press:
            return _Request(
                str(press.get("data") or "").strip(), button_message_id=press["message"].get("message_id"))
        message = update["message"]
        replied_to = message.get("reply_to_message") or {}
        context = RequestContext(replied_to=str(replied_to.get("text") or ""))
        return _Request(str(message.get("text") or "").strip(), context)

    async def _answer(self, request: _Request) -> bool:
        try:
            plan = await self._commands.dispatch_plan(request.text, request.context)
            if not await self._send_plan(plan, button_message_id=request.button_message_id):
                logger.warning("Telegram delivery failed for a command reply")
                return False
            return True
        except Exception as exc:
            safe_err = redact_text(str(exc), self._secrets)
            logger.exception("Bot command dispatch failed: %s", safe_err)
            if self._ops_notifier is not None:
                await self._ops_notifier.send(
                    f"Bot command error: {safe_err[:300]}",
                    severity="WARN",
                    alert_key="bot_dispatch_error",
                )
            await self._tg.send_message(
                self._allowed_chat_id,
                "⚠️ 这次没有处理成功，原因已记录。可以稍后重发一次。",
                parse_mode=None,
            )
            return False

    # --- Slow requests ----------------------------------------------------------------

    async def _show_progress(self, stages: asyncio.Queue[str]) -> None:
        """Acknowledge after a moment, then show each stage; remove the notice when cancelled."""
        notice: asyncio.Task[int | None] | None = None
        try:
            await asyncio.sleep(_ACK_AFTER_SEC)
            stage = "收到，前面还有请求在处理" if self._slow_slots.locked() else "收到，正在处理"
            while not stages.empty():
                stage = stages.get_nowait()
            notice = asyncio.create_task(self._tg.send_status(self._allowed_chat_id, f"{stage}{_CANCEL_HINT}"))
            await asyncio.shield(notice)
            while True:
                await self._tg.send_typing(self._allowed_chat_id)
                try:
                    stage = await asyncio.wait_for(stages.get(), timeout=_TYPING_EVERY_SEC)
                except TimeoutError:
                    continue
                notice_id = notice.result()
                if notice_id is not None:
                    await self._tg.edit_message(self._allowed_chat_id, notice_id, f"{stage}{_CANCEL_HINT}")
        finally:
            # The answer may arrive while the notice is still being sent: wait for its id, then remove it.
            notice_id = await notice if notice is not None else None
            if notice_id is not None:
                await self._tg.delete_message(self._allowed_chat_id, notice_id)

    @asynccontextmanager
    async def _progress(self, context: RequestContext) -> AsyncIterator[None]:
        stages: asyncio.Queue[str] = asyncio.Queue()
        context.on_stage = stages.put_nowait
        task = asyncio.create_task(self._show_progress(stages), name="intel-hub-bot-progress")
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _answer_slow(self, request: _Request) -> bool:
        async with self._progress(request.context):
            async with self._slow_slots:
                return await self._answer(request)

    async def _cancel_slow(self) -> None:
        running = [task for task in self._slow_tasks if not task.done()]
        for task in running:
            task.cancel()
        text = f"已停止 {len(running)} 个请求。" if running else "现在没有正在处理的请求。"
        await self._tg.send_message(self._allowed_chat_id, text, parse_mode=None)

    async def _accept_update(self, update: dict[str, Any]) -> None:
        """Answer quick commands right away and hand slow ones to a background task."""
        request = self._read_request(update)
        if request is None:
            return
        if "callback_query" in update:
            await self._tg.answer_callback(str(update["callback_query"].get("id") or ""))
        if not request.text:
            return
        if request.text.split()[0].split("@", 1)[0].lower() == "/cancel":
            await self._cancel_slow()
        elif self._commands.is_slow(request.text):
            task = asyncio.create_task(self._answer_slow(request), name="intel-hub-bot-request")
            self._slow_tasks.add(task)
            task.add_done_callback(self._slow_tasks.discard)
        else:
            await self._answer(request)

    # --- Polling ----------------------------------------------------------------------

    def start(self) -> None:
        """Start Telegram Long Polling task if not already running."""
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._poll_loop(), name="intel-hub-telegram-poller")

    async def close(self) -> None:
        """Stop polling and cancel requests that are still running."""
        self._stop_event.set()
        if self._task is None:
            return
        _, pending = await asyncio.wait([self._task], timeout=5.0)
        tasks: list[asyncio.Task[Any]] = [self._task, *self._slow_tasks]
        for task in (*pending, *self._slow_tasks):
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._task = None

    async def _load_offset(self) -> None:
        if self._offset is None and self._state is not None:
            uid, _, saved_ms = (await self._state.get(_LAST_UPDATE_KEY) or "").partition("@")
            if uid and now_utc_ms() - int(saved_ms) < _SAVED_UPDATE_MAX_AGE_MS:
                self._offset = int(uid) + 1

    async def _claim(self, update: dict[str, Any]) -> bool:
        """Record an update before running it, so a restart never repeats a command."""
        uid = update.get("update_id")
        if not isinstance(uid, int) or uid + 1 == self._offset:
            return False
        self._offset = uid + 1
        if self._state is not None:
            await self._state.set(_LAST_UPDATE_KEY, f"{uid}@{now_utc_ms()}")
        return True

    async def _poll_loop(self) -> None:
        await self._tg.set_commands(BOT_MENU)
        while not self._stop_event.is_set():
            wait_sec = self._poll_interval
            if self._on_alive is not None:
                self._on_alive()
            try:
                await self._load_offset()
                for upd in await self._tg.get_updates(offset=self._offset):
                    if await self._claim(upd):
                        await self._accept_update(upd)
                if failures := self._tg.poll_failures:
                    wait_sec = max(wait_sec, min(_MAX_POLL_WAIT_SEC, 2.0 ** min(failures, 10)))
            except TelegramConflictError as exc:
                logger.error("%s", exc)
                if self._ops_notifier is not None:
                    await self._ops_notifier.send(str(exc), severity="CRITICAL", alert_key="telegram_409")
                wait_sec = 30.0
            except Exception as exc:
                safe_err = redact_text(str(exc), self._secrets)
                logger.exception("Unexpected polling loop error: %s", safe_err)
                wait_sec = 5.0

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_sec)
            except asyncio.TimeoutError:
                continue
