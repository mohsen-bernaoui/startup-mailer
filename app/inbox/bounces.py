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
#: The whole enhanced status code, not only its class. The leading digit decides
#: whether a bounce is permanent; the rest is the only language-independent
#: statement of *why*, and it used to be matched and thrown away.
_STATUS_RE = re.compile(r"[Ss]tatus:\s*(?P<code>[45]\.\d+\.\d+)")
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
    #: Why the ones retired this pass failed, counted by reason. On the alert it
    #: is the difference between "clean the list" and "stop sending".
    reasons: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {
            "scanned": self.scanned,
            "permanent": self.permanent,
            "temporary": self.temporary,
            "already_known": self.already_known,
            "deferred": self.deferred,
            "marked_dead": len(self.permanent),
            "unmatched": self.unmatched,
            "reasons": self.reasons,
            "error": self.error,
        }


#: What a bounce actually says. The rate has been measured to four decimal
#: places since the guard was written; the reason was never recorded at all, and
#: these five call for very different responses.
NO_MAILBOX = "no_mailbox"      # the address was guessed wrong - clean the list
NO_DOMAIN = "no_domain"        # the domain is dead - the MX sweep should catch these
MAILBOX_FULL = "mailbox_full"  # temporary; the address is fine
BLOCKED = "blocked"            # reputation. A different problem entirely.
UNKNOWN_REASON = "unknown"     # kept as itself rather than forced into a bucket

#: RFC 3463 enhanced status codes, which are language-independent and therefore
#: tried first - the same reasoning `failed_recipient` already applies to
#: deciding whether a bounce is permanent.
_REASON_BY_CODE = {
    "5.1.1": NO_MAILBOX, "5.1.3": NO_MAILBOX, "5.1.6": NO_MAILBOX,
    "4.1.1": NO_MAILBOX,
    "5.1.2": NO_DOMAIN, "5.4.4": NO_DOMAIN, "5.1.10": NO_DOMAIN,
    "4.4.4": NO_DOMAIN,
    "5.2.2": MAILBOX_FULL, "4.2.2": MAILBOX_FULL,
}

#: Prose, for the DSNs that carry no usable code. English Gmail wording only,
#: which is why it is the fallback and not the rule.
_REASON_BY_PHRASE = (
    (NO_DOMAIN, ("domain not found", "host unknown", "unrouteable address",
                 "no such domain", "domaine introuvable")),
    (NO_MAILBOX, ("address not found", "user unknown", "no such user",
                  "does not exist", "recipient rejected", "mailbox unavailable",
                  "adresse introuvable", "n'existe pas")),
    (MAILBOX_FULL, ("mailbox full", "over quota", "quota exceeded", "boîte pleine")),
    # A server declining to route for an address at all. Their configuration,
    # not our reputation and not a dead domain - the MX resolves fine. Recorded
    # as unreadable on purpose: it is the honest answer, and both neighbouring
    # buckets would give advice that does not apply.
    (UNKNOWN_REASON, ("relay access denied", "relaying denied", "relay denied",
                      "unable to relay")),
    # Deliberately narrow, and narrower than it first was. This bucket means
    # "the problem is us" - it is the one that says stop sending rather than
    # clean the list, and a false positive here tells you to halt a campaign
    # over a guessed address. Generic words like "blocked", "policy" and
    # "not authorized" were catching recipient-side refusals and had to go:
    # `550 5.7.1 Relay access denied` is a server declining to accept mail for
    # an address, not a verdict on the sender.
    (BLOCKED, ("spam", "blacklist", "blocklist", "reputation", "rate limit",
               "too many messages", "bulk mail", "dmarc", "spf ", "unsolicited",
               # Phrases, not the bare word "blocked": that alone matched
               # recipient-side refusals like "relay access denied" and turned
               # somebody else's DNS into a verdict on this sender.
               "message blocked", "blocked due to", "sender denied")),
)


def bounce_reason(code: str, text: str) -> str:
    """Classify one bounce: a specific code, then the prose, then the code class.

    The order is the whole design, and the first version had it wrong. A
    ``5.7.x`` code means "refused by policy" and says nothing about *whose*
    policy - real servers use it for everything from a spam verdict to a missing
    mailbox they would rather not confirm. Trusting the class over the wording
    read ``550 5.7.0 Requested action not taken: mailbox unavailable`` as a
    reputation problem, on a domain with a perfectly live MX record. That is the
    most expensive way to be wrong here: ``blocked`` is the bucket that says stop
    sending, and a false one halts a campaign over a guessed address.

    So a specific code wins, the wording wins next, and the ``5.7.x`` class is
    the fallback for a refusal that explains itself no other way.
    """
    if code and code in _REASON_BY_CODE:
        return _REASON_BY_CODE[code]

    lowered = text.lower()
    for reason, phrases in _REASON_BY_PHRASE:
        if any(phrase in lowered for phrase in phrases):
            return reason

    if code.startswith(("5.7", "4.7")):
        return BLOCKED
    return UNKNOWN_REASON


@dataclass(frozen=True, slots=True)
class Failure:
    """What a DSN says: who failed, whether it is final, and why."""

    address: str
    permanent: bool
    #: The RFC 3463 code, empty when the DSN carried none.
    code: str
    reason: str
    #: The line a human would read, kept for the row's ``smtp_response`` - which
    #: has been holding a fixed placeholder rather than the actual response.
    detail: str


def failed_recipient(message: Message, own_address: str = "") -> Failure | None:
    """Read a DSN, or ``None`` if it names nobody we can act on.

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

    The status code used to be matched and then discarded - only its first digit
    was read, to decide ``permanent``. It is kept now, because "why" is the one
    thing about a bounce this product could not say.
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
    code = status.group("code") if status is not None else ""
    if code:
        permanent = code.startswith("5")
    else:
        lowered = text.lower()
        if any(hint in lowered for hint in TEMPORARY_HINTS):
            permanent = False
        else:
            permanent = any(hint in lowered for hint in PERMANENT_HINTS)

    return Failure(
        address=address.strip().lower(),
        permanent=permanent,
        code=code,
        reason=bounce_reason(code, text),
        detail=_detail(code, text),
    )


def _detail(code: str, text: str) -> str:
    """The most informative single line of the DSN, for the send row.

    Prefers the line carrying the status code, then the first line that reads
    like an explanation. Falls back to the opening line, which is better than
    the fixed string this column has been holding.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if code:
        for line in lines:
            if code in line and not line.lower().startswith("status:"):
                return f"{code} {line}"[:500]
    for line in lines:
        lowered = line.lower()
        if any(hint in lowered for hint in PERMANENT_HINTS + TEMPORARY_HINTS):
            return (f"{code} {line}" if code else line)[:500]
    opening = lines[0] if lines else ""
    return (f"{code} {opening}" if code else opening)[:500]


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
                if _apply(session, found, report):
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


def _apply(session: Session, failure: Failure, report: BounceReport) -> bool:
    address = failure.address
    recipient = (
        session.execute(select(Recipient).where(Recipient.email == address)).scalars().first()
    )
    if recipient is None:
        return False

    if not failure.permanent:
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
            # The actual response, which is what this column is named for. It
            # held the fixed string "bounce detected via IMAP" on every bounced
            # row, so ten bounces were ten identical records of nothing.
            smtp_response=failure.detail or "bounce detected via IMAP",
            bounce_reason=failure.reason,
        )
    )
    report.permanent.append(address)
    report.reasons[failure.reason] = report.reasons.get(failure.reason, 0) + 1
    return True


#: How far back the backfill reads. Longer than the standing scan's window
#: because it runs once, against bounces that may be months old.
BACKFILL_LOOKBACK_DAYS = 120


def backfill_reasons(session: Session, settings: Settings) -> dict[str, int]:
    """Fill in ``bounce_reason`` for bounces recorded before it existed.

    **A one-off, and deliberately not a change to** :func:`scan_bounces`. That
    function skips addresses already marked bounced for a reason worth keeping:
    IMAP SEARCH has day granularity, so every pass re-reads up to a week of
    history, and counting those again re-announced the same bounces and crossed
    the spike threshold for ever. Making it re-examine settled rows would reopen
    that on every future run to fix something that needs fixing once.

    So this reads the mailbox, matches each DSN to a bounced send that has no
    reason yet, and writes exactly that one column. It changes no recipient
    status, cancels no follow-ups, sends no alert and adds no row. Running it
    twice writes nothing the second time, because the rows it looks for are the
    ones still empty.
    """
    filled: dict[str, int] = {}
    pending = {
        send.recipient_id: send
        for send in session.execute(
            select(Send)
            .where(Send.status == SendStatus.BOUNCED.value, Send.bounce_reason == "")
        ).scalars()
    }
    if not pending:
        return filled

    by_email = {
        recipient.email: recipient.id
        for recipient in session.execute(
            select(Recipient).where(Recipient.id.in_(pending))
        ).scalars()
    }

    with mailbox(settings) as connection:
        uids: list[bytes] = []
        for sender in BOUNCE_SENDERS:
            uids.extend(
                search_since(connection, f'FROM "{sender}"', days=BACKFILL_LOOKBACK_DAYS)
            )
        for uid in dict.fromkeys(uids):
            message = fetch(connection, uid)
            if message is None or is_own_mail(message, settings):
                continue
            failure = failed_recipient(message, settings.gmail_user)
            if failure is None:
                continue
            send = pending.get(by_email.get(failure.address, -1))
            if send is None:
                continue
            send.bounce_reason = failure.reason
            send.smtp_response = failure.detail or send.smtp_response
            filled[failure.reason] = filled.get(failure.reason, 0) + 1
            del pending[send.recipient_id]

    session.flush()
    return filled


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
