"""Detect delivery failures and retire the addresses that caused them.

A bounced address that stays in rotation gets retried, drags the bounce rate up,
and a high bounce rate is what turns a personal Gmail into a suspended one.  This
scanner is the difference between a list that improves over time and one that
rots.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.message import Message

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Followup, Recipient, RecipientStatus, Send, SendStatus
from app.db.repositories import record_event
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

#: Delivery Status Notifications come from these, whatever the provider.
BOUNCE_SENDERS = ("mailer-daemon", "postmaster", "mail delivery subsystem", "mail delivery system")

_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")

#: RFC 3463 status codes: 5.x.x is permanent, 4.x.x is temporary.
_STATUS_RE = re.compile(r"[Ss]tatus:\s*(?P<code>[45])\.\d+\.\d+")
_FINAL_RECIPIENT_RE = re.compile(r"(?i)final-recipient:\s*rfc822;\s*(?P<email>\S+)")

PERMANENT_HINTS = (
    "address not found",
    "user unknown",
    "no such user",
    "does not exist",
    "recipient rejected",
    "unrouteable address",
    "mailbox unavailable",
    "domain not found",
    "host unknown",
)
TEMPORARY_HINTS = ("mailbox full", "over quota", "try again later", "temporarily deferred")


@dataclass(slots=True)
class BounceReport:
    scanned: int = 0
    #: Newly retired this scan.  Addresses already marked bounced land in
    #: ``already_known`` so a re-read of the same week does not re-alert.
    permanent: list[str] = field(default_factory=list)
    temporary: list[str] = field(default_factory=list)
    already_known: int = 0
    deferred: int = 0
    unmatched: int = 0
    error: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "scanned": self.scanned,
            "permanent": self.permanent,
            "temporary": self.temporary,
            "already_known": self.already_known,
            "deferred": self.deferred,
            "marked_dead": len(self.permanent),
            "unmatched": self.unmatched,
            "error": self.error,
        }


def failed_recipient(message: Message, own_address: str = "") -> tuple[str, bool] | None:
    """Extract ``(address, permanent)`` from a DSN, or ``None``.

    Order matters, and getting it wrong is expensive.  ``Final-Recipient`` and
    ``Status`` are definitive and language-independent; prose matching is a last
    resort that only works on English Gmail wording.  When the structured fields
    could not be read, a French or terse Postfix bounce carrying a hard
    ``5.1.1`` was classified as non-permanent and the dead address stayed in
    rotation - which is precisely the bounce rate this module exists to keep
    down.

    ``own_address`` is excluded because the prose fallback would otherwise
    happily name the *sender* as the failed recipient whenever a provider's
    wording mentions it first.
    """
    text = body_text(message)
    own = own_address.strip().lower()

    match = _FINAL_RECIPIENT_RE.search(text)
    address = match.group("email").strip("<>") if match else None

    if address is None or address.lower() == own:
        address = None
        for candidate in _EMAIL_RE.findall(text):
            lowered = candidate.lower()
            if lowered == own:
                continue
            if any(hint in lowered for hint in BOUNCE_SENDERS):
                continue
            address = candidate
            break
    if address is None:
        return None

    status = _STATUS_RE.search(text)
    if status is not None:
        permanent = status.group("code") == "5"
    else:
        lowered = text.lower()
        if any(hint in lowered for hint in TEMPORARY_HINTS):
            permanent = False
        else:
            permanent = any(hint in lowered for hint in PERMANENT_HINTS)

    return address.strip().lower(), permanent


def scan_bounces(session: Session, settings: Settings) -> BounceReport:
    report = BounceReport()
    if not settings.imap_enabled:
        report.error = "IMAP disabled"
        return report

    try:
        with mailbox(settings) as connection:
            uids: list[bytes] = []
            for sender in BOUNCE_SENDERS:
                uids.extend(search_since(connection, f'FROM "{sender}"'))
            for uid in dict.fromkeys(uids):
                message = fetch(connection, uid)
                if message is None:
                    continue
                # A critical-severity notification quotes the failing address, so
                # a bounce alert read back as a bounce would retire a recipient
                # on the strength of our own message about it.
                if is_own_mail(message, settings):
                    continue
                report.scanned += 1
                found = failed_recipient(message, settings.gmail_user)
                if found is None:
                    report.unmatched += 1
                    continue
                address, permanent = found
                if _apply(session, address, permanent, report):
                    continue
                report.unmatched += 1
    except ImapError as exc:
        report.error = str(exc)
        log.warning("inbox.bounce_scan_failed", error=str(exc))
        return report

    if report.permanent:
        record_event(
            session,
            "bounce.detected",
            f"{len(report.permanent)} address(es) marked dead after bouncing",
            level="info",
            payload={"addresses": report.permanent[:20]},
        )
    session.flush()
    return report


def _apply(session: Session, address: str, permanent: bool, report: BounceReport) -> bool:
    recipient = (
        session.execute(select(Recipient).where(Recipient.email == address)).scalars().first()
    )
    if recipient is None:
        return False

    if not permanent:
        # A full mailbox today may accept mail next week, so the address stays
        # usable - but the next attempt is pushed back rather than being made
        # tomorrow into the same full mailbox.
        report.temporary.append(address)
        deferred = _defer_followups(session, recipient.id)
        report.deferred += deferred
        return True

    if recipient.status == RecipientStatus.BOUNCED.value:
        # Already retired.  IMAP SEARCH has day granularity so every scan re-reads
        # up to a week of history; counting these again made the hourly job
        # re-announce the same bounces - and cross the spike threshold - for ever.
        report.already_known += 1
        return True

    recipient.status = RecipientStatus.BOUNCED.value
    followups.cancel_for(session, recipient.id, "bounced")

    # A bounce belongs to the message that bounced. Written without one, the row
    # had no campaign, so `send_filters(campaign_id=...)` excluded every bounce
    # from every per-campaign figure - a campaign's bounce rate was always 0.0%,
    # and the funnel chart, which draws Delivered as sent minus bounced, showed
    # no leak at all. The step and the template come along for the same reason:
    # a bounce on a follow-up is a fact about that follow-up.
    origin = (
        session.execute(
            select(Send)
            .where(
                Send.recipient_id == recipient.id,
                Send.status == SendStatus.SENT.value,
            )
            .order_by(Send.sent_at.desc())
        )
        .scalars()
        .first()
    )
    session.add(
        Send(
            recipient_id=recipient.id,
            campaign_id=origin.campaign_id if origin else None,
            template_id=origin.template_id if origin else None,
            step=origin.step if origin else 0,
            status=SendStatus.BOUNCED.value,
            smtp_response="bounce detected via IMAP",
        )
    )
    report.permanent.append(address)
    return True


#: How long to wait after a soft bounce before trying that mailbox again.
SOFT_BOUNCE_DEFER_DAYS = 7


def _defer_followups(session: Session, recipient_id: int) -> int:
    """Push pending follow-ups back after a temporary failure."""
    pending = session.execute(
        select(Followup).where(
            Followup.recipient_id == recipient_id,
            Followup.sent_at.is_(None),
            Followup.cancelled_at.is_(None),
        )
    ).scalars()
    horizon = datetime.now() + timedelta(days=SOFT_BOUNCE_DEFER_DAYS)
    count = 0
    for followup in pending:
        if followup.due_at < horizon:
            followup.due_at = horizon
            count += 1
    return count
