"""Twilio WhatsApp: reliable, paid.

Called over plain HTTP rather than through the Twilio SDK, so selecting a
different backend does not pull an unused dependency into the image.

Note for long-running deployments: the Twilio *sandbox* session expires every 72
hours unless you upgrade, so a container meant to run for weeks needs a paid
sender number.
"""

from __future__ import annotations

import httpx

from app.logging import get_logger
from app.notify.base import Notification

log = get_logger(__name__)

API_ROOT = "https://api.twilio.com/2010-04-01"
TIMEOUT_SECONDS = 20.0


class TwilioNotifier:
    name = "twilio"

    def __init__(self, account_sid: str, auth_token: str, sender: str, recipient: str) -> None:
        self.account_sid = account_sid.strip()
        self.auth_token = auth_token.strip()
        self.sender = _as_whatsapp(sender)
        self.recipient = _as_whatsapp(recipient)

    def send(self, notification: Notification) -> bool:
        if not (self.account_sid and self.auth_token and self.sender and self.recipient):
            log.warning("notify.twilio.unconfigured", kind=notification.kind)
            return False
        try:
            response = httpx.post(
                f"{API_ROOT}/Accounts/{self.account_sid}/Messages.json",
                auth=(self.account_sid, self.auth_token),
                data={"From": self.sender, "To": self.recipient, "Body": notification.text},
                timeout=TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            log.warning("notify.twilio.failed", kind=notification.kind, error=str(exc))
            return False

        if response.status_code >= 400:
            log.warning(
                "notify.twilio.rejected",
                kind=notification.kind,
                status=response.status_code,
                body=response.text[:200],
            )
            return False
        log.info("notify.twilio.sent", kind=notification.kind)
        return True


def _as_whatsapp(number: str) -> str:
    number = number.strip()
    if not number:
        return ""
    return number if number.startswith("whatsapp:") else f"whatsapp:{number}"
