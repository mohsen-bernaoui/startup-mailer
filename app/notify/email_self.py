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
from app.sending.smtp_client import GmailSender, SmtpAuthError, build_message
from app.settings import NOTIFICATION_HEADER, Settings

log = get_logger(__name__)

#: Enough to read on a lock screen without opening the message.
SUBJECT_LIMIT = 90

_PREFIX = {
    Severity.INFO: "[mailer]",
    Severity.HIGH: "[mailer!]",
    Severity.CRITICAL: "[mailer!!]",
}


def _subject(notification: Notification) -> str:
    """Severity and the first line, so the notification is triageable unopened.

    A digest of several events has no single first line worth promoting, so it
    says how many instead.
    """
    prefix = _PREFIX[notification.severity]
    first = notification.text.strip().splitlines()[0] if notification.text.strip() else ""
    if notification.kind == "digest":
        lines = len(notification.text.strip().splitlines())
        return f"{prefix} {lines} updates"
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

        message = build_message(
            to=recipient,
            subject=_subject(notification),
            body=notification.text,
            settings=self._settings,
            attachment=None,
            message_id=notification.message_id or None,
        )
        # Marks the message as ours for the inbox scanner.  Set after assembly
        # because ``build_message`` owns the standard headers.
        message[NOTIFICATION_HEADER] = "1"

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
