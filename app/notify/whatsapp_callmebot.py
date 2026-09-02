"""CallMeBot: free personal WhatsApp alerts, no account needed.

Pairing is manual and one-time; nothing here can do it for you:

1. save ``+34 621 331 709`` to your phone contacts
2. WhatsApp it exactly ``I allow callmebot to send me messages``
3. it replies with your personal API key -> ``CALLMEBOT_APIKEY``

It is a third-party best-effort service rate-limited to roughly one message a
minute, which is why the dispatcher coalesces.  Good enough for "you got a
reply"; not something to depend on for anything you must not miss.
"""

from __future__ import annotations

import httpx

from app.logging import get_logger
from app.notify.base import Notification

log = get_logger(__name__)

ENDPOINT = "https://api.callmebot.com/whatsapp.php"
TIMEOUT_SECONDS = 20.0


class CallMeBotNotifier:
    name = "callmebot"

    def __init__(self, phone: str, apikey: str) -> None:
        self.phone = phone.strip()
        self.apikey = apikey.strip()

    def send(self, notification: Notification) -> bool:
        if not (self.phone and self.apikey):
            log.warning("notify.callmebot.unconfigured", kind=notification.kind)
            return False
        try:
            response = httpx.get(
                ENDPOINT,
                params={"phone": self.phone, "text": notification.text, "apikey": self.apikey},
                timeout=TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            # Never re-raised: a notification failure must not interrupt sending.
            log.warning("notify.callmebot.failed", kind=notification.kind, error=str(exc))
            return False

        if response.status_code >= 400:
            log.warning(
                "notify.callmebot.rejected",
                kind=notification.kind,
                status=response.status_code,
                body=response.text[:200],
            )
            return False
        log.info("notify.callmebot.sent", kind=notification.kind)
        return True
