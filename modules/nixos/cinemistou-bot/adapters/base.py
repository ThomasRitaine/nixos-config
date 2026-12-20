#!/usr/bin/env python3
"""Abstract channel adapter protocol and shared types/errors."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class BillingGuardrailError(RuntimeError):
    """Raised when an outbound message violates a hard €0.00 billing invariant."""


class WindowExpiredError(BillingGuardrailError):
    """Raised when no active <24h free customer service window exists for the recipient."""


class QuotaExceededError(BillingGuardrailError):
    """Raised when the monthly outbound reply cap has been reached."""


class MetaApiError(RuntimeError):
    """Raised when the Meta Graph API returns a non-2xx error response."""

    def __init__(self, status_code: int, error_code: int | None, message: str) -> None:
        self.status_code = status_code
        self.error_code = error_code
        self.message = message
        super().__init__(f"Meta Graph API HTTP {status_code} (code={error_code}): {message}")


@dataclass(frozen=True)
class InboundMessage:
    wamid: str
    sender_id: str
    text: str
    timestamp: int
    interactive_id: str | None = None


@dataclass(frozen=True)
class ReplyButton:
    id: str
    title: str


@dataclass(frozen=True)
class ListRow:
    id: str
    title: str
    description: str = ""


class ChannelAdapter(Protocol):
    def send_text(self, recipient_id: str, text: str) -> dict: ...

    def send_buttons(self, recipient_id: str, body: str, buttons: list[ReplyButton]) -> dict: ...

    def send_list(
        self,
        recipient_id: str,
        body: str,
        button_label: str,
        rows: list[ListRow],
    ) -> dict: ...
