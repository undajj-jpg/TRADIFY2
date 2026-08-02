"""Push alerts to Telegram and/or Discord — halts and daily summaries.

Configured purely by environment variables (never config.yaml, so alert
credentials stay out of the repo):

  TRADIFY_TELEGRAM_TOKEN + TRADIFY_TELEGRAM_CHAT_ID   -> Telegram bot message
  TRADIFY_DISCORD_WEBHOOK                              -> Discord webhook

Alerts are fire-and-forget on daemon threads: an unreachable webhook must
never block or crash the trading loop.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import urllib.parse
import urllib.request
from typing import List, Optional

log = logging.getLogger("tradify.alerts")


class Alerter:
    def __init__(
        self,
        telegram_token: Optional[str] = None,
        telegram_chat: Optional[str] = None,
        discord_webhook: Optional[str] = None,
    ):
        self.telegram_token = telegram_token if telegram_token is not None else os.environ.get("TRADIFY_TELEGRAM_TOKEN", "")
        self.telegram_chat = telegram_chat if telegram_chat is not None else os.environ.get("TRADIFY_TELEGRAM_CHAT_ID", "")
        self.discord_webhook = discord_webhook if discord_webhook is not None else os.environ.get("TRADIFY_DISCORD_WEBHOOK", "")

    @property
    def enabled(self) -> bool:
        return bool((self.telegram_token and self.telegram_chat) or self.discord_webhook)

    def targets(self) -> List[str]:
        out = []
        if self.telegram_token and self.telegram_chat:
            out.append("telegram")
        if self.discord_webhook:
            out.append("discord")
        return out

    def send(self, message: str) -> None:
        """Dispatch to all configured channels without blocking the caller."""
        if not self.enabled:
            return
        threading.Thread(target=self._send_sync, args=(message,), daemon=True, name="alert").start()

    # -- internals ---------------------------------------------------------

    def _send_sync(self, message: str) -> None:
        if self.telegram_token and self.telegram_chat:
            self._post(
                f"https://api.telegram.org/bot{self.telegram_token}/sendMessage",
                {"chat_id": self.telegram_chat, "text": message},
                "telegram",
            )
        if self.discord_webhook:
            self._post(self.discord_webhook, {"content": message[:1900]}, "discord")

    @staticmethod
    def _post(url: str, payload: dict, name: str) -> None:
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
        except Exception as exc:  # noqa: BLE001 - alerting must never crash the bot
            log.warning("%s alert failed: %s", name, exc)
