"""Gmail SMTP, message assembly, and the dry-run writer.

Gmail specifics worth knowing before debugging an auth failure: this needs an
**App Password**, which requires 2-Step Verification on the account. A normal
account password is rejected outright with ``535``.
"""

from __future__ import annotations

import contextlib
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path

from app.logging import get_logger
from app.settings import Settings

log = get_logger(__name__)

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
SMTP_TIMEOUT = 60


class SmtpAuthError(RuntimeError):
    """Gmail rejected the credentials.  Not retryable - stop and tell someone."""


class SmtpPermanentError(RuntimeError):
    """A 5xx for this recipient.  The address is bad; do not retry it."""


class SmtpTransientError(RuntimeError):
    """A 4xx or a dropped connection.  Worth retrying with backoff."""


@dataclass(slots=True)
class SendResult:
    ok: bool
    response: str
    message_id: str = ""


def build_message(
    *,
    to: str,
    subject: str,
    body: str,
    settings: Settings,
    attachment: Path | None = None,
    message_id: str | None = None,
    in_reply_to: str = "",
    references: str = "",
) -> EmailMessage:
    """Assemble a plain-text message with the CV attached.

    Deliberately plain text with no HTML part, no tracking pixel and no shortened
    links: for a personal application from a personal Gmail, those are what push
    a message into spam, and they buy nothing here. **That is still true.** The
    threading headers below are addressing, not content - they add nothing to
    render and nothing to track, and this function must never learn HTML.

    ``in_reply_to`` and ``references`` put a follow-up in the thread it
    continues. Without them the follow-up subjects - which begin ``Re:`` - were
    starting a new conversation while claiming to answer one, and the recipient
    saw two unrelated messages instead of a thread. A ``Re:`` that is not a reply
    is a small dishonesty, and mail clients and spam filters both read these
    headers to decide what a message is.
    """
    message = EmailMessage()
    message["From"] = formataddr((settings.sender_name, settings.gmail_user))
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    # Supplied when the caller needs to recognise a reply to this exact message;
    # generated otherwise, as it always was.
    message["Message-ID"] = message_id or make_msgid(
        domain=settings.gmail_user.split("@")[-1] or "localhost"
    )
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
        # The whole chain, not only the parent: a client that reads only
        # In-Reply-To threads correctly, one that reads References threads
        # reliably. Same reasoning as `build_notification`.
        message["References"] = references or in_reply_to
    if settings.reply_to:
        message["Reply-To"] = settings.reply_to
    message.set_content(body)

    if attachment is not None and attachment.exists():
        data = attachment.read_bytes()
        message.add_attachment(
            data,
            maintype="application",
            subtype="pdf" if attachment.suffix.lower() == ".pdf" else "octet-stream",
            filename=attachment.name,
        )
    return message


class GmailSender:
    """A reconnecting SMTP connection.

    A campaign can run for hours between messages, and Gmail will drop an idle
    connection long before that, so the connection is re-established whenever it
    turns out to be dead rather than kept alive by polling.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._smtp: smtplib.SMTP | None = None

    def _connect(self) -> smtplib.SMTP:
        smtp = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT)
        smtp.ehlo()
        smtp.starttls()
        smtp.ehlo()
        try:
            smtp.login(self._settings.gmail_user, self._settings.gmail_app_password)
        except smtplib.SMTPAuthenticationError as exc:
            smtp.close()
            raise SmtpAuthError(
                f"Gmail rejected the credentials ({exc.smtp_code}). "
                "Check GMAIL_APP_PASSWORD is a 16-character App Password and that "
                "2-Step Verification is enabled on the account."
            ) from exc
        log.info("smtp.connected", user=self._settings.gmail_user)
        return smtp

    def _ensure(self) -> smtplib.SMTP:
        if self._smtp is not None:
            try:
                status = self._smtp.noop()[0]
                if status == 250:
                    return self._smtp
            except (smtplib.SMTPException, OSError):
                pass
            self.close()
        self._smtp = self._connect()
        return self._smtp

    def send(self, message: EmailMessage) -> SendResult:
        try:
            smtp = self._ensure()
            refused = smtp.send_message(message)
        except SmtpAuthError:
            raise
        except smtplib.SMTPRecipientsRefused as exc:
            raise SmtpPermanentError(f"recipient refused: {exc.recipients}") from exc
        except smtplib.SMTPResponseException as exc:
            self.close()
            text = f"{exc.smtp_code} {exc.smtp_error!r}"
            if 500 <= exc.smtp_code < 600:
                raise SmtpPermanentError(text) from exc
            raise SmtpTransientError(text) from exc
        except (smtplib.SMTPException, OSError) as exc:
            self.close()
            raise SmtpTransientError(f"{type(exc).__name__}: {exc}") from exc

        if refused:
            raise SmtpPermanentError(f"recipient refused: {refused}")
        return SendResult(ok=True, response="250 accepted", message_id=message["Message-ID"] or "")

    def verify_credentials(self) -> tuple[bool, str]:
        """Log in and disconnect.  Used by the health check and the boot check so
        a bad password surfaces immediately rather than on the first send."""
        try:
            smtp = self._connect()
        except SmtpAuthError as exc:
            return False, str(exc)
        except (smtplib.SMTPException, OSError) as exc:
            return False, f"{type(exc).__name__}: {exc}"
        smtp.quit()
        return True, "ok"

    def close(self) -> None:
        if self._smtp is not None:
            with contextlib.suppress(smtplib.SMTPException, OSError):
                self._smtp.quit()
            self._smtp = None


def write_preview(message: EmailMessage, directory: Path, index: int) -> Path:
    """Dry-run output: a real ``.eml`` you can open in any mail client.

    Writing the actual assembled message - attachment included - is what makes a
    dry run worth anything: it proves the CV is attached and opens, rather than
    just printing a subject line.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{index:04d}.eml"
    path.write_bytes(bytes(message))
    return path
