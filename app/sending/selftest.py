"""Send a template to yourself, so nothing goes out unread.

Rendering a template proves it *can* render. It says nothing about whether the
result is worth sending: whether the paragraphs survive a real mail client,
whether the CV is attached and opens, whether the greeting reads correctly when
the domain carries no company name.

Follow-ups were worse off than the initial mail. The campaign preview renders
step 0 only, so steps 1 and 2 - the messages most likely to annoy someone who
did not answer the first - were mailed to strangers having been read by nobody.

So every template, follow-ups included, has to arrive in your own inbox and be
approved before a live campaign may use it. The message sent is the real thing:
the same renderer, the same assembly, the same attachment. Only the recipient and
a subject marker differ, plus a footer showing the second rendering you would
otherwise never see.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage

from sqlalchemy.orm import Session

from app.db.models import Template
from app.db.repositories import record_event
from app.logging import get_logger
from app.sending.smtp_client import GmailSender, build_message
from app.sending.templates import (
    MOCK_EMAIL,
    MOCK_EMAIL_NO_COMPANY,
    company_from_domain,
    content_hash,
    render,
)
from app.settings import NOTIFICATION_HEADER, Settings

log = get_logger(__name__)

#: Marks the subject so a test can never be mistaken for a real application in
#: your own inbox, and so a reply to one is obviously not a lead.
SUBJECT_MARKER = "[TEST]"

FOOTER_RULE = "\n\n" + "-" * 62 + "\n"


class SelfTestError(RuntimeError):
    """The test could not be sent.  Never raised past the API layer."""


@dataclass(frozen=True, slots=True)
class SelfTest:
    to: str
    subject: str
    body: str
    attached: bool


def build_test_email(template: Template, settings: Settings) -> tuple[EmailMessage, SelfTest]:
    """The real message, plus a footer covering the case you cannot otherwise see.

    The body above the rule is byte-for-byte what a recipient at a company domain
    receives.  Below it is the same template rendered for a mailbox provider,
    where ``company`` is empty - a fifth of this corpus - and the mock values used
    to produce both.  Reading them in one message is the only way to check both
    branches without sending two.
    """
    recipient = settings.notification_recipient
    if not recipient:
        raise SelfTestError(
            "no address to send the test to - set REPLY_TO or GMAIL_USER in .env"
        )

    try:
        real = render(template, MOCK_EMAIL, settings)
        fallback = render(template, MOCK_EMAIL_NO_COMPANY, settings)
    except Exception as exc:
        raise SelfTestError(f"{type(exc).__name__}: {exc}") from exc

    resume = settings.resume_for(template.name)
    attachment = resume if resume.is_file() else None
    body = (
        real.body
        + FOOTER_RULE
        + f"This is a test of template '{template.name}' "
        + f"(variant {template.variant}, "
        + (f"follow-up {template.step}" if template.step else "initial message")
        + ").\n"
        + f"Everything above the line is exactly what {MOCK_EMAIL} would receive.\n\n"
        + f"Mock recipient : {MOCK_EMAIL}\n"
        + f"Company name   : {company_from_domain(MOCK_EMAIL.split('@')[1])!r}\n"
        + f"CV attached    : {'yes, ' + resume.name if attachment else 'NO'}\n"
        + FOOTER_RULE
        + f"Same template for a mailbox provider ({MOCK_EMAIL_NO_COMPANY}), where no\n"
        + "company name can be derived and the wording has to stand without one:\n\n"
        + f"Subject: {fallback.subject}\n\n"
        + fallback.body
    )

    message = build_message(
        to=recipient,
        subject=f"{SUBJECT_MARKER} {real.subject}",
        body=body,
        settings=settings,
        attachment=attachment,
    )
    # Keeps it out of the reply scanner, exactly as for notification mail: this
    # lands in the mailbox that scanner reads.
    message[NOTIFICATION_HEADER] = "1"

    return message, SelfTest(
        to=recipient,
        subject=real.subject,
        body=real.body,
        attached=attachment is not None,
    )


def send_test(session: Session, template: Template, settings: Settings) -> SelfTest:
    """Mail the template to yourself and record that it went.

    Recorded before approval is possible, and separately from it, so "sent" and
    "you have read it and say it is good" stay two different facts.
    """
    message, result = build_test_email(template, settings)

    sender = GmailSender(settings)
    try:
        sender.send(message)
    except Exception as exc:
        raise SelfTestError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        sender.close()

    template.test_sent_at = datetime.now()
    template.test_sent_to = result.to
    record_event(
        session,
        "template.tested",
        f"Template '{template.name}' sent to {result.to} for review",
        payload={"template_id": template.id, "attached": result.attached},
    )
    session.flush()
    log.info("template.test_sent", template=template.name, to=result.to)
    return result


def approve(session: Session, template: Template) -> None:
    """Record that you read this exact text and it is good to send."""
    if template.test_sent_at is None:
        raise SelfTestError(
            "send the template to yourself first - approving something you have "
            "not read is the failure this check exists to prevent"
        )
    template.approved_at = datetime.now()
    template.approved_hash = content_hash(template)
    record_event(
        session,
        "template.approved",
        f"Template '{template.name}' approved for live campaigns",
        payload={"template_id": template.id},
    )
    session.flush()


def revoke(session: Session, template: Template, reason: str = "") -> None:
    """Withdraw approval.  Called on edit, and available by hand."""
    if template.approved_at is None and not template.approved_hash:
        return
    template.approved_at = None
    template.approved_hash = ""
    record_event(
        session,
        "template.approval_revoked",
        f"Template '{template.name}' needs re-approval" + (f": {reason}" if reason else ""),
        level="info",
        payload={"template_id": template.id},
    )
    session.flush()
