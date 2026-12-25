"""Telegram Long Polling update dispatcher enforcing single-operator auth (L5)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from typing import Any, Protocol

from src.bot.commands import BotCommands, CommandPlan
from src.bot.telegram_client import TelegramClient, TelegramConflictError
from src.common.time_utils import now_utc_ms
from src.redaction import redact_text

logger = logging.getLogger(__name__)

_MAX_SLOW_REQUESTS = 2
_ACK_AFTER_SEC = 0.8
_TYPING_EVERY_SEC = 4.0
_LAST_UPDATE_KEY = "telegram_last_update"
# Telegram may restart its numbering after a quiet week, so an old saved position is not trusted.
_SAVED_UPDATE_MAX_AGE_MS = 6 * 86_400_000


class StateStore(Protocol):
    """Small persistent key/value store."""

    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str) -> None: ...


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
        """Accept ONLY messages where both chat.id and from.id match TELEGRAM_CHAT_ID."""
        msg = update.get("message")
        if not isinstance(msg, dict):
            return False
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        try:
            chat_id = int(chat["id"])
            from_id = int(sender["id"])
        except (KeyError, TypeError, ValueError):
            return False
        return chat_id == self._allowed_chat_id and from_id == self._allowed_chat_id

    async def _send_plan(self, plan: CommandPlan) -> bool:
        """Send a command plan's chunks and optional HTML document attachment."""
        if not plan.chunks and not plan.html_path:
            return True
        return await self._tg.deliver_digest(
            self._allowed_chat_id, chunks=plan.chunks, html_path=plan.html_path, doc_filename=plan.doc_filename)

    async def handle_update(self, update: dict[str, Any]) -> bool:
        """Process one Telegram update to completion; silently drop unauthorized updates."""
        text = self._authorized_text(update)
        if text is None:
            return False
        return await self._answer(text) if text else True

    def _authorized_text(self, update: dict[str, Any]) -> str | None:
        if not self.is_authorized(update):
            logger.warning("Dropped unauthorized Telegram update_id=%s", update.get("update_id"))
            return None
        return str(update["message"].get("text") or "").strip()

    async def _answer(self, text: str) -> bool:
        try:
            if not await self._send_plan(await self._commands.dispatch_plan(text)):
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

    async def _show_progress(self) -> None:
        """Acknowledge after a moment, then keep the typing indicator on; clean up when cancelled."""
        notice: asyncio.Task[int | None] | None = None
        try:
            await asyncio.sleep(_ACK_AFTER_SEC)
            queued = "，前面还有请求在处理" if self._slow_slots.locked() else ""
            notice = asyncio.create_task(self._tg.send_status(
                self._allowed_chat_id, f"收到，正在处理{queued}。发送 /cancel 可以停止。"))
            await asyncio.shield(notice)
            while True:
                await self._tg.send_typing(self._allowed_chat_id)
                await asyncio.sleep(_TYPING_EVERY_SEC)
        finally:
            # The answer may arrive while the notice is still being sent: wait for its id, then remove it.
            notice_id = await notice if notice is not None else None
            if notice_id is not None:
                await self._tg.delete_message(self._allowed_chat_id, notice_id)

    @asynccontextmanager
    async def _progress(self) -> AsyncIterator[None]:
        task = asyncio.create_task(self._show_progress(), name="intel-hub-bot-progress")
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _answer_slow(self, text: str) -> bool:
        async with self._progress():
            async with self._slow_slots:
                return await self._answer(text)

    async def _cancel_slow(self) -> None:
        running = [task for task in self._slow_tasks if not task.done()]
        for task in running:
            task.cancel()
        text = f"已停止 {len(running)} 个请求。" if running else "现在没有正在处理的请求。"
        await self._tg.send_message(self._allowed_chat_id, text, parse_mode=None)

    async def _accept_update(self, update: dict[str, Any]) -> None:
        """Answer quick commands right away and hand slow ones to a background task."""
        text = self._authorized_text(update)
        if not text:
            return
        if text.split()[0].split("@", 1)[0].lower() == "/cancel":
            await self._cancel_slow()
        elif self._commands.is_slow(text):
            task = asyncio.create_task(self._answer_slow(text), name="intel-hub-bot-request")
            self._slow_tasks.add(task)
            task.add_done_callback(self._slow_tasks.discard)
        else:
            await self._answer(text)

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
        while not self._stop_event.is_set():
            wait_sec = self._poll_interval
            if self._on_alive is not None:
                self._on_alive()
            try:
                await self._load_offset()
                for upd in await self._tg.get_updates(offset=self._offset):
                    if await self._claim(upd):
                        await self._accept_update(upd)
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
