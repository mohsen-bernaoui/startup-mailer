"""Notifications to your own inbox, over the Gmail account already configured.

The point of this backend is that it needs nothing new.  Every other channel
here depends on a third party you must first go and register with - CallMeBot
wants a pairing message its bot answers only when it feels like it, Twilio wants
an account and a sandbox re-joined every 72 hours, Meta wants a business app.
This one reuses ``GMAIL_USER`` and ``GMAIL_APP_PASSWORD``, without which the
application cannot send anything at all, so if the mailer works then so does
this.

The message lands in the same mailbox the reply scanner reads, which is exactly
why it carries :data:`~app.settings.NOTIFICATION_HEADER`: the scanner uses it to
recognise our own mail rather than inferring it from the sender.
"""

from __future__ import annotations

from app.logging import get_logger
from app.notify.base import Notification, Severity
from app.notify.message import build_notification
from app.sending.smtp_client import GmailSender, SmtpAuthError
from app.settings import Settings

log = get_logger(__name__)

#: Enough to read on a lock screen without opening the message.
SUBJECT_LIMIT = 90

_PREFIX = {
    Severity.INFO: "[mailer]",
    Severity.HIGH: "[mailer!]",
    Severity.CRITICAL: "[mailer!!]",
}


def _subject(notification: Notification) -> str:
    """Severity, then what the message is about.

    A written subject when the sender supplied one, which is the point: promoting
    the first line of the body meant a one-line notification had a subject
    identical to its body, and an inbox full of those tells you nothing until you
    open every one.

    The old behaviour remains as the fallback, for the notifications that have no
    subject of their own and for a digest, which has no single first line worth
    promoting and says how many instead.
    """
    prefix = _PREFIX[notification.severity]
    if notification.subject:
        return f"{prefix} {notification.subject}"[:SUBJECT_LIMIT]
    if notification.kind == "digest":
        lines = len(notification.text.strip().splitlines())
        return f"{prefix} {lines} updates"
    first = notification.text.strip().splitlines()[0] if notification.text.strip() else ""
    subject = f"{prefix} {first}" if first else f"{prefix} {notification.kind}"
    return subject[:SUBJECT_LIMIT]


class EmailNotifier:
    name = "email"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def send(self, notification: Notification) -> bool:
        recipient = self._settings.notification_recipient
        if not recipient:
            log.warning("notify.email.unconfigured", kind=notification.kind)
            return False

        # `build_notification`, not `build_message`: the latter assembles the job
        # applications, and the reason they carry no HTML part is the reason it
        # must not learn how. See app/notify/message.py.
        message = build_notification(
            to=recipient,
            subject=_subject(notification),
            text=notification.text,
            html=notification.html,
            settings=self._settings,
            message_id=notification.message_id or None,
            in_reply_to=notification.in_reply_to,
            references=notification.references,
        )

        # A fresh connection each time rather than the worker's long-lived one:
        # notifications are rare, and sharing an SMTP connection between the
        # sending loop and the dispatcher thread buys nothing worth the risk.
        sender = GmailSender(self._settings)
        try:
            sender.send(message)
        except SmtpAuthError as exc:
            # Never re-raised: a notification failure must not interrupt sending.
            log.warning("notify.email.auth_failed", kind=notification.kind, error=str(exc))
            return False
        # Same rule, any transport failure: broad, and never re-raised.
        except Exception as exc:
            log.warning("notify.email.failed", kind=notification.kind, error=str(exc))
            return False
        finally:
            sender.close()

        log.info("notify.email.sent", kind=notification.kind, to=recipient)
        return True
