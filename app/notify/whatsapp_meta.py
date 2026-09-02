"""Meta WhatsApp Cloud API: official, free for service messages.

Highest setup cost of the three - it needs a Meta Business account, a verified
phone number and app review - and the lowest running cost once that is done.

Sends a ``text`` message, which Meta only permits inside a 24-hour customer
service window.  Outside that window Meta requires a pre-approved template, so
if alerts stop arriving after a quiet day, that is why.
"""

from __future__ import annotations

import httpx

from app.logging import get_logger
from app.notify.base import Notification

log = get_logger(__name__)

API_VERSION = "v21.0"
TIMEOUT_SECONDS = 20.0


class MetaCloudNotifier:
    name = "meta"

    def __init__(self, phone_number_id: str, access_token: str, recipient: str) -> None:
        self.phone_number_id = phone_number_id.strip()
        self.access_token = access_token.strip()
        self.recipient = recipient.strip().lstrip("+")

    def send(self, notification: Notification) -> bool:
        if not (self.phone_number_id and self.access_token and self.recipient):
            log.warning("notify.meta.unconfigured", kind=notification.kind)
            return False
        try:
            response = httpx.post(
                f"https://graph.facebook.com/{API_VERSION}/{self.phone_number_id}/messages",
                headers={"Authorization": f"Bearer {self.access_token}"},
                json={
                    "messaging_product": "whatsapp",
                    "to": self.recipient,
                    "type": "text",
                    "text": {"body": notification.text},
                },
                timeout=TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            log.warning("notify.meta.failed", kind=notification.kind, error=str(exc))
            return False

        if response.status_code >= 400:
            log.warning(
                "notify.meta.rejected",
                kind=notification.kind,
                status=response.status_code,
                body=response.text[:200],
            )
            return False
        log.info("notify.meta.sent", kind=notification.kind)
        return True
