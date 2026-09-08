"""The notifier contract and the backend registry."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from app.logging import get_logger
from app.settings import Settings

log = get_logger(__name__)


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
    #: Set only when the sender wants to recognise a reply to this exact
    #: message later.  The email backend stamps it as the ``Message-ID``, and a
    #: reply's ``In-Reply-To`` then names it - which is what authenticates a
    #: command sent by mail, since a forger would have to guess a random token.
    #: Empty for every other notification, which keeps the default behaviour.
    message_id: str = ""
    #: Written, not lifted from the first line of ``text``.  Promoting the first
    #: line meant a one-line notification - a reply, a bounce, the daily digest -
    #: had a subject identical to its body, which is a subject that tells you
    #: nothing you would not learn by opening it.  Empty falls back to the old
    #: behaviour, so a caller that has not been converted still works.
    subject: str = ""
    #: The rich part.  Empty for the channels that cannot show it - WhatsApp gets
    #: ``text`` and always will.
    html: str = ""
    #: Set to answer inside an existing conversation rather than start a new one.
    in_reply_to: str = ""
    references: str = ""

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


class FanOutNotifier:
    """Send the same notification through several channels.

    Configuring more than one is the point: CallMeBot is a free best-effort
    service that can stop answering with no warning, while email reuses
    credentials the application cannot run without.  Neither is allowed to take
    the other down, so a backend that raises or returns False is logged and the
    rest still go out.  Success means *any* channel delivered - the message
    reached you, which is all the caller wanted.
    """

    def __init__(self, notifiers: list[Notifier]) -> None:
        self._notifiers = notifiers
        self.name = "+".join(n.name for n in notifiers) or "none"

    def send(self, notification: Notification) -> bool:
        delivered = False
        for notifier in self._notifiers:
            try:
                delivered = notifier.send(notification) or delivered
            # Broad on purpose: a notifier must never propagate, and one channel
            # failing must not stop the ones after it in the list.
            except Exception as exc:
                log.warning(
                    "notify.backend_failed",
                    backend=notifier.name,
                    kind=notification.kind,
                    error=str(exc),
                )
        return delivered


def _build_one(name: str, settings: Settings) -> Notifier | None:
    """Construct one backend, or ``None`` if it cannot work.

    Imports are local so that an unused backend's dependencies and configuration
    never load - selecting ``none`` should not require a Twilio account.
    """
    if name == "email":
        from app.notify.email_self import EmailNotifier

        return EmailNotifier(settings)
    if name == "callmebot":
        from app.notify.whatsapp_callmebot import CallMeBotNotifier

        return CallMeBotNotifier(phone=settings.whatsapp_to, apikey=settings.callmebot_apikey)
    if name == "twilio":
        from app.notify.whatsapp_twilio import TwilioNotifier

        return TwilioNotifier(
            account_sid=settings.twilio_account_sid,
            auth_token=settings.twilio_auth_token,
            sender=settings.twilio_whatsapp_from,
            recipient=settings.whatsapp_to,
        )
    if name == "meta":
        from app.notify.whatsapp_meta import MetaCloudNotifier

        return MetaCloudNotifier(
            phone_number_id=settings.meta_phone_number_id,
            access_token=settings.meta_access_token,
            recipient=settings.whatsapp_to,
        )
    return None


def build_notifier(settings: Settings) -> Notifier:
    """Build every channel named in ``NOTIFY_BACKEND``.

    An unconfigured channel is dropped here, once, with a line in the log - not
    left in to fail on every notification for the life of the process.
    """
    notifiers: list[Notifier] = []
    for name in settings.notify_backends:
        problem = settings.notifier_problems(name)
        if problem:
            log.warning("notify.backend_skipped", backend=name, reason=problem)
            continue
        notifier = _build_one(name, settings)
        if notifier is not None:
            notifiers.append(notifier)

    if not notifiers:
        from app.notify.null import NullNotifier

        return NullNotifier()
    if len(notifiers) == 1:
        return notifiers[0]
    return FanOutNotifier(notifiers)
