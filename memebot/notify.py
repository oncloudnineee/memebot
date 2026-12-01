"""Optional Telegram alerts. Failures are logged and never interrupt trading."""

from __future__ import annotations

import logging

from .http import HttpClient
from .logutil import log_event, register_secret

log = logging.getLogger("memebot.notify")


class Notifier:
    enabled = False

    async def send(self, text: str) -> None:
        return None


class RecordingNotifier(Notifier):
    """Keeps messages in memory (tests, and the `check` command)."""

    enabled = True

    def __init__(self) -> None:
        self.messages: list[str] = []

    async def send(self, text: str) -> None:
        self.messages.append(text)


class TelegramNotifier(Notifier):
    enabled = True

    def __init__(self, http: HttpClient, token: str, chat_id: str):
        self.http = http
        self.token = token
        self.chat_id = chat_id
        register_secret(token)

    async def send(self, text: str) -> None:
        try:
            await self.http.post_json(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={"chat_id": self.chat_id, "text": text[:4000], "disable_web_page_preview": True},
                retries=1, label="telegram",
            )
        except Exception as exc:
            log_event(log, "telegram_send_failed", logging.WARNING, error=type(exc).__name__)
