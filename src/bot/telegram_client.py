"""Pure-httpx Telegram Long Polling client with HTML-to-plain fallback and redaction (L5)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

import httpx

from src.bot.replies import Buttons, reply_markup
from src.pipeline.digest_synthesizer import split_telegram_html, strip_html_tags
from src.redaction import redact_text

logger = logging.getLogger(__name__)

_MAX_RATE_LIMIT_RETRIES = 2
_MAX_RATE_LIMIT_WAIT_SEC = 60.0


def _retry_after_sec(resp: httpx.Response) -> float:
    """Read parameters.retry_after from a 429 body; fall back to a short pause."""
    try:
        return max(0.0, float(resp.json()["parameters"]["retry_after"]))
    except (ValueError, KeyError, TypeError):
        return 3.0


class TelegramConflictError(RuntimeError):
    """Raised on HTTP 409 when another polling consumer holds the bot token."""


class TelegramClient:
    """Async Telegram Bot API client over outbound Long Polling."""

    def __init__(
        self,
        bot_token: str,
        *,
        secrets: Iterable[str] = (),
        transport: httpx.AsyncBaseTransport | None = None,
        poll_timeout_sec: int = 30,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._token = bot_token.strip()
        self._base_url = f"https://api.telegram.org/bot{self._token}"
        self._secrets = tuple({*secrets, self._token})
        self._poll_timeout = max(1, int(poll_timeout_sec))
        self._sleep_fn = sleep_fn
        self._username = ""
        self.poll_failures = 0  # polls that failed in a row
        self._client = httpx.AsyncClient(
            timeout=float(self._poll_timeout + 15),
            follow_redirects=False,
            transport=transport,
        )

    async def close(self) -> None:
        """Close owned httpx.AsyncClient."""
        await self._client.aclose()

    async def get_updates(self, *, offset: int | None = None, timeout: int | None = None) -> list[dict[str, Any]]:
        """Poll Telegram getUpdates; raise TelegramConflictError on 409."""
        poll_t = self._poll_timeout if timeout is None else max(0, int(timeout))
        params: dict[str, Any] = {
            "timeout": poll_t,
            "allowed_updates": '["message", "callback_query"]',
        }
        if offset is not None:
            params["offset"] = offset

        try:
            resp = await self._client.get(f"{self._base_url}/getUpdates", params=params)
        except httpx.HTTPError as exc:
            return self._poll_failed(f"transport error: {exc}")

        if resp.status_code == 409:
            raise TelegramConflictError("Telegram 409 Conflict: duplicate polling consumer active")
        if resp.status_code >= 400:
            return self._poll_failed(f"HTTP {resp.status_code}: {resp.text[:300]}")

        payload = resp.json()
        if not payload.get("ok"):
            return self._poll_failed(f"ok=false: {str(payload)[:200]}")
        if self.poll_failures:
            logger.info("Telegram getUpdates works again after %d failure(s)", self.poll_failures)
            self.poll_failures = 0
        result = payload.get("result")
        return result if isinstance(result, list) else []

    def _poll_failed(self, reason: str) -> list[dict[str, Any]]:
        """Count a failed poll, and log it only at 1, 2, 4, 8… in a row so that an outage cannot fill the log."""
        self.poll_failures += 1
        if self.poll_failures.bit_count() == 1:
            logger.warning(
                "Telegram getUpdates failed %d time(s) in a row: %s", self.poll_failures, redact_text(reason, self._secrets))
        return []

    async def _call(self, method: str, **request: Any) -> httpx.Response | None:
        """POST one Bot API method, waiting out rate limits; None means the transport failed."""
        for attempt in range(_MAX_RATE_LIMIT_RETRIES + 1):
            try:
                resp = await self._client.post(f"{self._base_url}/{method}", **request)
            except httpx.HTTPError as exc:
                logger.warning("Telegram %s transport error: %s", method, redact_text(str(exc), self._secrets))
                return None
            if resp.status_code != 429 or attempt == _MAX_RATE_LIMIT_RETRIES:
                return resp
            wait_sec = _retry_after_sec(resp)
            if wait_sec > _MAX_RATE_LIMIT_WAIT_SEC:
                return resp
            logger.warning("Telegram %s rate limited; retrying in %.0fs", method, wait_sec)
            await self._sleep_fn(wait_sec)
        return None

    def _log_rejection(self, method: str, resp: httpx.Response) -> None:
        logger.warning(
            "Telegram %s error (%s): %s", method, resp.status_code, redact_text(resp.text[:300], self._secrets))

    async def send_status(self, chat_id: int, text: str) -> int | None:
        """Send a short plain-text notice and return its message id, or None on failure."""
        resp = await self._call("sendMessage", json={"chat_id": chat_id, "text": text})
        if resp is None:
            return None
        if resp.status_code >= 400:
            self._log_rejection("sendMessage", resp)
            return None
        message_id = (resp.json().get("result") or {}).get("message_id")
        return message_id if isinstance(message_id, int) else None

    async def edit_message(
        self, chat_id: int, message_id: int, text: str, *, buttons: Buttons | None = None,
        parse_mode: str | None = "HTML",
    ) -> bool:
        """Replace the text and buttons of one of the bot's own messages."""
        body: dict[str, Any] = {
            "chat_id": chat_id, "message_id": message_id, "text": text, "disable_web_page_preview": True}
        if parse_mode:
            body["parse_mode"] = parse_mode
        markup = reply_markup(buttons or [])
        if markup:
            body["reply_markup"] = markup
        resp = await self._call("editMessageText", json=body)
        if resp is None:
            return False
        if resp.status_code == 400 and "message is not modified" in resp.text:
            return True
        if resp.status_code >= 400:
            self._log_rejection("editMessageText", resp)
            return False
        return True

    async def answer_callback(self, callback_id: str) -> None:
        """Stop the loading animation of a pressed button."""
        resp = await self._call("answerCallbackQuery", json={"callback_query_id": callback_id})
        if resp is not None and resp.status_code >= 400:
            self._log_rejection("answerCallbackQuery", resp)

    async def get_username(self) -> str:
        """Return the bot's public name, or an empty string while Telegram cannot be reached."""
        if not self._username:
            resp = await self._call("getMe", json={})
            try:
                payload = resp.json() if resp is not None and resp.status_code == 200 else {}
            except ValueError:
                return ""
            self._username = str((payload.get("result") or {}).get("username") or "")
        return self._username

    async def set_commands(self, commands: list[tuple[str, str]]) -> None:
        """Publish the command menu shown next to the input field."""
        listed = [{"command": name, "description": description} for name, description in commands]
        resp = await self._call("setMyCommands", json={"commands": listed})
        if resp is not None and resp.status_code >= 400:
            self._log_rejection("setMyCommands", resp)

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        """Remove one of the bot's own notices; a leftover notice is harmless."""
        resp = await self._call("deleteMessage", json={"chat_id": chat_id, "message_id": message_id})
        if resp is not None and resp.status_code >= 400:
            self._log_rejection("deleteMessage", resp)

    async def send_typing(self, chat_id: int) -> None:
        """Show the typing indicator; Telegram clears it by itself after a few seconds."""
        await self._call("sendChatAction", json={"chat_id": chat_id, "action": "typing"})

    async def _post_single_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None,
        disable_web_page_preview: bool,
        buttons: Buttons | None = None,
    ) -> bool:
        body: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": disable_web_page_preview,
        }
        if parse_mode:
            body["parse_mode"] = parse_mode
        markup = reply_markup(buttons or [])
        if markup:
            body["reply_markup"] = markup

        resp = await self._call("sendMessage", json=body)
        if resp is None:
            return False

        if resp.status_code == 400 and parse_mode == "HTML":
            logger.warning("Telegram HTML rejected (400), retrying plain text")
            plain = strip_html_tags(text)[:4096]
            return await self._post_single_message(
                chat_id, plain, parse_mode=None, disable_web_page_preview=disable_web_page_preview, buttons=buttons
            )

        if resp.status_code >= 400:
            self._log_rejection("sendMessage", resp)
            return False
        return True

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = "HTML",
        disable_web_page_preview: bool = True,
        buttons: Buttons | None = None,
    ) -> bool:
        """Send text safely within Telegram's 4096-char ceiling; buttons go below the last part."""
        if len(text) > 3800:
            paragraphs = [p for p in text.split("\n\n") if p.strip()]
            chunks = split_telegram_html(paragraphs or [text], max_chars=3800)
        else:
            chunks = [text]
        for number, chunk in enumerate(chunks, start=1):
            if not await self._post_single_message(
                chat_id, chunk, parse_mode=parse_mode, disable_web_page_preview=disable_web_page_preview,
                buttons=buttons if number == len(chunks) else None,
            ):
                return False  # sending the rest would leave a gap in the middle of the text
        return True

    async def send_chunks(
        self,
        chat_id: int,
        chunks: list[str],
        *,
        parse_mode: str | None = "HTML",
        start_at: int = 0,
        on_chunk_sent: Callable[[int], Awaitable[None]] | None = None,
        buttons: Buttons | None = None,
    ) -> bool:
        """Send pre-split messages from start_at, stopping at the first failure."""
        for idx in range(max(0, int(start_at)), len(chunks)):
            ok = await self.send_message(
                chat_id, chunks[idx], parse_mode=parse_mode, buttons=buttons if idx == len(chunks) - 1 else None)
            if not ok:
                return False
            if on_chunk_sent is not None:
                await on_chunk_sent(idx + 1)
        return True

    async def send_document(
        self,
        chat_id: int,
        filename: str,
        content: bytes,
        *,
        caption: str = "",
        parse_mode: str | None = "HTML",
    ) -> bool:
        """Upload a single-file document; HTML caption falls back to plain text on 400."""
        data: dict[str, str] = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption[:1024]
            if parse_mode:
                data["parse_mode"] = parse_mode
        files = {"document": (filename, content, "text/html; charset=utf-8")}
        resp = await self._call("sendDocument", data=data, files=files)
        if resp is None:
            return False
        if resp.status_code == 400 and parse_mode == "HTML" and caption:
            logger.warning("Telegram HTML caption rejected (400), retrying plain text")
            return await self.send_document(
                chat_id, filename, content,
                caption=strip_html_tags(caption)[:1024], parse_mode=None)
        if resp.status_code >= 400:
            self._log_rejection("sendDocument", resp)
            return False
        return True

    async def deliver_digest(
        self,
        chat_id: int,
        *,
        chunks: list[str],
        start_at: int = 0,
        on_chunk_sent: Callable[[int], Awaitable[None]] | None = None,
        html_path: str | None = None,
        doc_already_sent: bool = False,
        doc_filename: str = "",
        doc_caption: str = "",
        on_doc_sent: Callable[[], Awaitable[None]] | None = None,
        buttons: Buttons | None = None,
    ) -> bool:
        """Send chunks then (optionally) the HTML attachment, resumable across ticks."""
        sent_ok = await self.send_chunks(
            chat_id, chunks, parse_mode="HTML", start_at=start_at, on_chunk_sent=on_chunk_sent,
            buttons=buttons)
        if not sent_ok:
            return False
        if doc_already_sent or not html_path:
            return True
        path = Path(html_path)
        if not path.is_file():
            logger.warning("Digest HTML missing on disk; skipping document send")
            return True
        try:
            content = await asyncio.to_thread(path.read_bytes)
            ok = await self.send_document(
                chat_id, doc_filename or path.name, content,
                caption=doc_caption, parse_mode="HTML" if doc_caption else None)
        except Exception as exc:  # document read/send must fail resumably, never crash
            logger.warning("Digest document delivery failed: %s", redact_text(str(exc), self._secrets))
            return False
        if not ok:
            return False
        if on_doc_sent is not None:
            await on_doc_sent()
        return True
