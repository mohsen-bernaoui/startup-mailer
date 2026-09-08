"""Assembling a notification into an email.

Deliberately *not* an extension of :func:`app.sending.smtp_client.build_message`.
That function assembles the job applications, and its docstring is explicit about
why they carry no HTML part, no tracking pixel and no shortened links: those are
what push a personal application into spam, and a suspended Gmail ends the whole
project. Giving it an ``html`` argument would leave that hazard one keyword away
for ever.

So the HTML lives here, where the campaign sender cannot reach it. The two
builders share nothing but the standard library.
"""

from __future__ import annotations

from email.message import EmailMessage
from email.message import Message as MailMessage
from email.utils import formataddr, formatdate, make_msgid

from app.logging import get_logger
from app.notify.render import Message
from app.settings import NOTIFICATION_HEADER, Settings

log = get_logger(__name__)


def build_notification(
    *,
    to: str,
    subject: str,
    text: str,
    html: str = "",
    settings: Settings,
    message_id: str | None = None,
    in_reply_to: str = "",
    references: str = "",
) -> EmailMessage:
    """A message to yourself: plain text always, HTML when there is one.

    The plain part is first and is written rather than derived. It is what the
    mail-command parser reads, what a watch renders, and what survives a client
    that strips the rest - so it is the message, and the HTML is the improvement.

    ``in_reply_to`` and ``references`` are what make an answer land in the
    conversation you asked from rather than as a new email at the top of your
    inbox. Both are set from the message being answered; ``References`` carries
    the whole chain so a long thread does not fragment.
    """
    message = EmailMessage()
    message["From"] = formataddr((settings.sender_name, settings.gmail_user))
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = message_id or make_msgid(
        domain=settings.gmail_user.split("@")[-1] or "localhost"
    )
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
        # The chain, not just the parent: a client that only sees In-Reply-To
        # threads correctly, one that reads References threads *reliably*.
        message["References"] = references or in_reply_to
    if settings.reply_to:
        message["Reply-To"] = settings.reply_to

    message.set_content(text)
    if html:
        message.add_alternative(html, subtype="html")

    # Marks the message as ours for the inbox scanners, which read the very
    # mailbox this lands in. Set last, because `add_alternative` rewrites the
    # top-level content headers.
    message[NOTIFICATION_HEADER] = "1"
    return message


def send_reply(settings: Settings, answer: Message, *, to_message: MailMessage) -> bool:
    """Answer inside the conversation the command arrived in.

    Sent here and now rather than handed to the dispatcher. The queue coalesces,
    and merging two answers would put one thread's reply in another's; it also
    holds during quiet hours, and an answer to something you asked thirty seconds
    ago arriving at eight in the morning reads as the feature being broken.

    Never raises: a failed answer must not stop the scan that produced it, and
    the command itself has already been carried out.
    """
    from app.sending.smtp_client import GmailSender

    recipient = settings.notification_recipient
    if not recipient:
        log.warning("commands.answer_unconfigured", subject=answer.subject)
        return False

    parent = str(to_message.get("Message-ID", "")).strip()
    chain = f"{to_message.get('References', '')} {parent}".strip()
    message = build_notification(
        to=recipient,
        subject=f"Re: {str(to_message.get('Subject', '')).removeprefix('Re: ')}"
        if to_message.get("Subject")
        else answer.subject,
        text=answer.text,
        html=answer.html,
        settings=settings,
        in_reply_to=parent,
        references=chain,
    )

    sender = GmailSender(settings)
    try:
        sender.send(message)
    # Broad on purpose, and the same rule the notifiers follow: a notification
    # problem never propagates into the thing that triggered it.
    except Exception as exc:
        log.warning("commands.answer_failed", error=str(exc), subject=answer.subject)
        return False
    finally:
        sender.close()
    log.info("commands.answered", subject=answer.subject)
    return True
