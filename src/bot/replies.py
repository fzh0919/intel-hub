"""What a command hands back to the chat: text, buttons and an optional document (L5)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

_MAX_COMMAND_BYTES = 64  # Telegram's limit for callback_data


@dataclass(frozen=True, slots=True)
class Button:
    """An inline button; pressing it runs ``command`` as if it had been typed."""

    label: str
    command: str

    @property
    def fits(self) -> bool:
        """False when Telegram would reject the button because its command is too long."""
        return len(self.command.encode("utf-8")) <= _MAX_COMMAND_BYTES


Buttons = list[list[Button]]


@dataclass(slots=True)
class CommandPlan:
    """Outbound message chunks plus optional buttons and an optional HTML attachment.

    ``in_place`` lets a button press update the message it belongs to instead of adding a new one.
    """

    chunks: list[str]
    html_path: str | None = None
    doc_filename: str = ""
    buttons: Buttons = field(default_factory=list)
    in_place: bool = False


@dataclass(slots=True)
class RequestContext:
    """Circumstances of a message: what it replies to and how to show progress."""

    replied_to: str = ""
    on_stage: Callable[[str], None] = lambda _stage: None


def in_rows(buttons: Iterable[Button], per_row: int) -> Buttons:
    """Lay buttons out in rows of equal length."""
    flat = list(buttons)
    return [flat[start : start + per_row] for start in range(0, len(flat), per_row)]


def reply_markup(buttons: Buttons) -> dict[str, Any] | None:
    """Convert to Telegram's inline keyboard, leaving out buttons whose command is too long."""
    rows = [
        [{"text": button.label, "callback_data": button.command} for button in row if button.fits]
        for row in buttons
    ]
    rows = [row for row in rows if row]
    return {"inline_keyboard": rows} if rows else None
