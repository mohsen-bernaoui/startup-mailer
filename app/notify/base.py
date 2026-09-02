"""The notifier contract and the backend registry."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from app.settings import Settings


class Severity(StrEnum):
    """How loud an event is.

    ``CRITICAL`` is the only level that ignores quiet hours, and it is reserved
    for things that stop the application working at all - a rejected app
    password, a crash loop.  ``HIGH`` is for things you would want to know about
    the same day: a reply, a bounce spike.
    """

    INFO = "info"
    HIGH = "high"
    CRITICAL = "critical"


@dataclass(frozen=True, slots=True)
class Notification:
    kind: str
    text: str
    severity: Severity = Severity.INFO
    created_at: datetime = field(default_factory=datetime.now)

    @property
    def urgent(self) -> bool:
        return self.severity is Severity.CRITICAL


@runtime_checkable
class Notifier(Protocol):
    """Sends one message.  Implementations must not raise: a broken notifier is
    never allowed to stop a send, so failures are logged and swallowed by the
    dispatcher, and backends should return False rather than throw."""

    name: str

    def send(self, notification: Notification) -> bool: ...


def build_notifier(settings: Settings) -> Notifier:
    """Pick the backend named in ``NOTIFY_BACKEND``.

    Imports are local so that an unused backend's dependencies and configuration
    never load - selecting ``none`` should not require a Twilio account.
    """
    backend = settings.notify_backend

    if backend == "callmebot":
        from app.notify.whatsapp_callmebot import CallMeBotNotifier

        return CallMeBotNotifier(
            phone=settings.whatsapp_to, apikey=settings.callmebot_apikey
        )
    if backend == "twilio":
        from app.notify.whatsapp_twilio import TwilioNotifier

        return TwilioNotifier(
            account_sid=settings.twilio_account_sid,
            auth_token=settings.twilio_auth_token,
            sender=settings.twilio_whatsapp_from,
            recipient=settings.whatsapp_to,
        )
    if backend == "meta":
        from app.notify.whatsapp_meta import MetaCloudNotifier

        return MetaCloudNotifier(
            phone_number_id=settings.meta_phone_number_id,
            access_token=settings.meta_access_token,
            recipient=settings.whatsapp_to,
        )

    from app.notify.null import NullNotifier

    return NullNotifier()
