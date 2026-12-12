"""Telegram Long Polling update dispatcher enforcing single-operator auth (L5)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from typing import Any

from src.bot.commands import BotCommands
from src.bot.telegram_client import TelegramClient, TelegramConflictError
from src.redaction import redact_text

logger = logging.getLogger(__name__)


class BotHandler:
    """Authorizes incoming Telegram updates and drives outbound Long Polling."""

    def __init__(
        self,
        *,
        telegram_client: TelegramClient,
        commands: BotCommands,
        allowed_chat_id: int,
        ops_notifier: Any = None,
        secrets: Iterable[str] = (),
        poll_interval_sec: float = 1.0,
    ) -> None:
        self._tg = telegram_client
        self._commands = commands
        self._allowed_chat_id = int(allowed_chat_id)
        self._ops_notifier = ops_notifier
        self._secrets = tuple(secrets)
        self._poll_interval = max(0.1, float(poll_interval_sec))
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._offset: int | None = None

    def is_authorized(self, update: dict[str, Any]) -> bool:
        """Accept ONLY messages where both chat.id and from.id match TELEGRAM_CHAT_ID."""
        msg = update.get("message")
        if not isinstance(msg, dict):
            return False
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        try:
            chat_id = int(chat.get("id"))
            from_id = int(sender.get("id"))
        except (TypeError, ValueError):
            return False
        return chat_id == self._allowed_chat_id and from_id == self._allowed_chat_id

    async def _send_plan(self, plan: Any) -> bool:
        """Send a command plan's chunks and optional HTML document attachment."""
        if plan.html_path:
            return await self._tg.deliver_digest(
                self._allowed_chat_id,
                chunks=plan.chunks,
                start_at=plan.start_at,
                on_chunk_sent=plan.on_chunk_sent,
                html_path=plan.html_path,
                doc_already_sent=plan.doc_already_sent,
                doc_filename=plan.doc_filename,
                on_doc_sent=plan.on_doc_sent,
            )
        if plan.chunks:
            return await self._tg.send_chunks(
                self._allowed_chat_id,
                plan.chunks,
                parse_mode="HTML",
                start_at=plan.start_at,
                on_chunk_sent=plan.on_chunk_sent,
            )
        return True

    async def handle_update(self, update: dict[str, Any]) -> bool:
        """Process one Telegram update; silently drop unauthorized updates."""
        if not self.is_authorized(update):
            logger.warning("Dropped unauthorized Telegram update_id=%s", update.get("update_id"))
            return False

        msg = update["message"]
        text = str(msg.get("text") or "").strip()
        if not text:
            return True

        try:
            plan = await self._commands.dispatch_with_hook(text)
            try:
                sent_ok = await self._send_plan(plan)
                if (plan.chunks or plan.html_path) and sent_ok and plan.on_sent is not None:
                    await plan.on_sent()
                elif (plan.chunks or plan.html_path) and not sent_ok and plan.on_sent is not None:
                    logger.warning("Telegram delivery failed; skipped post-send commit for command")
                    if self._ops_notifier is not None:
                        await self._ops_notifier.send(
                            "Manual /digest run delivery failed; digest remains unsent",
                            severity="WARN",
                            alert_key="digest_manual_tg",
                        )
            finally:
                if plan.hold_lock is not None and plan.hold_lock.locked():
                    plan.hold_lock.release()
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
                "⚠️ 处理指令时发生内部错误，已记录告警。",
                parse_mode=None,
            )
            return False

    def start(self) -> None:
        """Start Telegram Long Polling task if not already running."""
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._poll_loop(), name="intel-hub-telegram-poller")

    async def close(self) -> None:
        """Stop Long Polling loop cleanly."""
        self._stop_event.set()
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._task, timeout=5.0)
        except asyncio.TimeoutError:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                logger.info("Telegram polling task cancelled on shutdown")
        except asyncio.CancelledError:
            logger.info("Telegram polling task cancelled")
        finally:
            self._task = None

    async def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            wait_sec = self._poll_interval
            try:
                updates = await self._tg.get_updates(offset=self._offset)
                for upd in updates:
                    uid = upd.get("update_id")
                    if isinstance(uid, int):
                        self._offset = uid + 1
                    await self.handle_update(upd)
            except asyncio.CancelledError:
                raise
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
