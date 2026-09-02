"""Detect genuine replies.

This is the event the whole system exists to produce, so it does three things at
once: marks the recipient ``replied``, cancels their pending follow-ups so they
are never chased after answering, and returns the addresses so the caller can
send a high-priority WhatsApp ping.

Opt-outs are handled here too.  The templates promise that replying "no" stops
further mail, and a promise like that has to be kept automatically.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from email.utils import parseaddr

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import blocklist
from app.db.models import Recipient, RecipientStatus, Send, SendStatus
from app.db.repositories import record_event
from app.inbox.bounces import BOUNCE_SENDERS
from app.inbox.client import (
    ImapError,
    body_text,
    fetch,
    is_own_mail,
    mailbox,
    search_since,
)
from app.logging import get_logger
from app.sending import followups
from app.settings import Settings

log = get_logger(__name__)

#: Automatic replies are not answers, and treating them as one would silence the
#: follow-up that might actually land.
AUTO_REPLY_HINTS = (
    "out of office",
    "auto-reply",
    "autoreply",
    "automatic reply",
    "absence du bureau",
    "réponse automatique",
    "reponse automatique",
    "on vacation",
    "congé",
    "conge annuel",
)

#: Opt-out phrases must be unambiguous, because acting on one is irreversible in
#: practice: the company is blocked, its follow-ups cancelled, and it never
#: appears in a campaign again.
#:
#: A bare ``\bstop\b`` used to be in this list and matched "please stop by our
#: office next week to discuss" - blocking a company that was inviting you in.
#: Nothing here may match a word that occurs naturally in a friendly reply:
#: either the whole message is a refusal, or the phrase is an explicit request.
OPT_OUT_PATTERNS = (
    # A reply whose entire body is "no" / "non".
    re.compile(r"\A\s*(?:no|non)[.!]?\s*\Z", re.IGNORECASE),
    re.compile(r"\bunsubscribe\b", re.IGNORECASE),
    re.compile(r"\bremove me\b", re.IGNORECASE),
    re.compile(r"\btake me off\b", re.IGNORECASE),
    re.compile(r"\bdo not (?:contact|email|write to) me\b", re.IGNORECASE),
    re.compile(r"\bstop (?:emailing|contacting|writing to) me\b", re.IGNORECASE),
    re.compile(r"\bne plus (?:me )?(?:contacter|écrire|ecrire)\b", re.IGNORECASE),
    re.compile(r"\bne me contactez plus\b", re.IGNORECASE),
    re.compile(r"\bd[ée]sabonn?(?:er|ez)\b", re.IGNORECASE),
    re.compile(r"\bse d[ée]sinscrire\b", re.IGNORECASE),
)


@dataclass(slots=True)
class ReplyReport:
    scanned: int = 0
    replies: list[str] = field(default_factory=list)
    opt_outs: list[str] = field(default_factory=list)
    auto_replies: int = 0
    error: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "scanned": self.scanned,
            "replies": self.replies,
            "opt_outs": self.opt_outs,
            "auto_replies": self.auto_replies,
            "error": self.error,
        }


def is_auto_reply(subject: str, headers: dict[str, str], text: str) -> bool:
    if headers.get("auto-submitted", "").lower().startswith("auto-"):
        return True
    if headers.get("x-autoreply") or headers.get("x-autorespond"):
        return True
    if headers.get("precedence", "").lower() in ("bulk", "auto_reply", "junk"):
        return True
    haystack = f"{subject}\n{text[:2000]}".lower()
    return any(hint in haystack for hint in AUTO_REPLY_HINTS)


def opt_out_phrase(text: str) -> str:
    """The phrase that makes this an opt-out, or ``""``.

    Returned rather than a bool so the decision is recorded on the recipient and
    a wrong block can be seen and undone.
    """
    head = _strip_quoted(text)[:600]
    for pattern in OPT_OUT_PATTERNS:
        match = pattern.search(head)
        if match is not None:
            return match.group(0).strip()
    return ""


def _strip_quoted(text: str) -> str:
    """Drop the quoted original beneath a reply.

    Our own template ends with an opt-out sentence, so scanning the quoted copy
    would make every reply look like an opt-out.
    """
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(">"):
            continue
        if _QUOTE_HEADER.match(stripped):
            break
        lines.append(line)
    return "\n".join(lines)


_QUOTE_HEADER = re.compile(
    r"(?i)^(?:-{2,}\s*$|on .{0,80}wrote:$|le .{0,80}a écrit\s*:$|from:\s|de\s*:\s)"
)


def is_opt_out(text: str) -> bool:
    return bool(opt_out_phrase(text))


def scan_replies(session: Session, settings: Settings) -> ReplyReport:
    report = ReplyReport()
    if not settings.imap_enabled:
        report.error = "IMAP disabled"
        return report

    try:
        with mailbox(settings) as connection:
            for uid in search_since(connection, "ALL"):
                message = fetch(connection, uid)
                if message is None:
                    continue
                # Skipped before ``scanned`` is incremented: our own alerts are
                # not mail anyone sent us, and counting them makes the scan
                # totals grow with every notification.
                if is_own_mail(message, settings):
                    continue
                report.scanned += 1

                sender = parseaddr(message.get("From", ""))[1].strip().lower()
                if not sender or any(hint in sender for hint in BOUNCE_SENDERS):
                    continue

                # Only a sender we actually wrote to can be replying to us.
                # Matching against the whole recipients table meant any of the
                # 11,000 extracted companies could mark itself "replied" - and be
                # excluded from every future campaign - just by emailing about
                # something unrelated.
                recipient = (
                    session.execute(
                        select(Recipient)
                        .join(Send, Send.recipient_id == Recipient.id)
                        .where(
                            Recipient.email == sender,
                            Send.status == SendStatus.SENT.value,
                        )
                    )
                    .scalars()
                    .first()
                )
                if recipient is None:
                    continue

                subject = str(message.get("Subject", ""))
                headers = {k.lower(): str(v) for k, v in message.items()}
                text = body_text(message)

                if is_auto_reply(subject, headers, text):
                    report.auto_replies += 1
                    continue

                phrase = opt_out_phrase(text)
                if phrase:
                    # Goes on the blacklist, not just the recipient row, so it
                    # survives re-extraction and is visible with its reason.
                    recipient.optout_phrase = phrase[:255]
                    blocklist.block_recipient(
                        session,
                        recipient,
                        reason=f'replied "{phrase}"',
                        source=blocklist.OPTOUT,
                    )
                    followups.cancel_for(session, recipient.id, "opted out")
                    report.opt_outs.append(sender)
                    continue

                if recipient.status != RecipientStatus.REPLIED.value:
                    recipient.status = RecipientStatus.REPLIED.value
                    followups.cancel_for(session, recipient.id, "replied")
                    report.replies.append(sender)
    except ImapError as exc:
        report.error = str(exc)
        log.warning("inbox.reply_scan_failed", error=str(exc))
        return report

    for address in report.replies:
        record_event(
            session,
            "reply.received",
            f"Reply from {address} - check your inbox",
            level="high",
            payload={"email": address},
        )
    if report.opt_outs:
        record_event(
            session,
            "optout.received",
            f"{len(report.opt_outs)} recipient(s) asked not to be contacted again",
            level="high",
            payload={"addresses": report.opt_outs},
        )
    session.flush()
    return report
