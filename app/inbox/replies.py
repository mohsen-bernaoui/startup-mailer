"""Detect genuine replies.

This is the event the whole system exists to produce, so it does three things at
once: marks the recipient ``replied``, cancels their pending follow-ups so they
are never chased after answering, and returns the addresses so the caller can
send a high-priority WhatsApp ping.

Every newly stored message is returned for that ping, whatever it turned out to
be. What a reply *says* decides whether the company is chased again; it does not
decide whether you hear about it. The two were tangled together, and the cost was
a real answer sitting in the database with nothing anywhere saying it had come.

Opt-outs are handled here too.  The templates promise that replying "no" stops
further mail, and a promise like that has to be kept automatically.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from hashlib import sha1

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import blocklist
from app.db.models import Recipient, RecipientStatus, Reply, ReplyKind, Send, SendStatus
from app.db.repositories import DEBUG, last_event, record_event
from app.extract.tlds import is_consumer_domain
from app.inbox.bounces import BOUNCE_SENDERS
from app.inbox.client import (
    LOOKBACK_DAYS,
    ImapError,
    body_text,
    fetch,
    is_own_mail,
    mailbox,
    search_since,
    subject_of,
)
from app.logging import get_logger
from app.sending import followups
from app.settings import Settings, get_settings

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
    #: Addresses discarded as automatic, each with the phrase that decided it.
    #: The count alone was thrown away with the report, so a real reply
    #: misclassified as an out-of-office vanished with nothing to argue against.
    discarded: list[dict[str, str]] = field(default_factory=list)
    #: Senders with no matching send. Usually ordinary mail, occasionally a
    #: reply from a different address than the one written to - which is
    #: unanswerable unless it is recorded.
    unmatched: list[str] = field(default_factory=list)
    #: Replies from a different person at a company we did write to. Kept
    #: separate only so the scan event can say where they came from; they are
    #: ordinary replies in every other respect.
    from_colleagues: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "scanned": self.scanned,
            "replies": self.replies,
            "opt_outs": self.opt_outs,
            "auto_replies": self.auto_replies,
            "discarded": self.discarded,
            "unmatched": self.unmatched[:20],
            "from_colleagues": self.from_colleagues,
            "error": self.error,
        }

    @property
    def found_something(self) -> bool:
        """Whether this pass is worth a row in the activity feed.

        ``unmatched`` deliberately does not count: mail from senders nobody
        wrote to is the owner's ordinary correspondence, and every scan sees
        some.
        """
        return bool(self.replies or self.opt_outs or self.auto_replies or self.error)

    def summary(self) -> str:
        """One line saying what the pass actually did, for the event log."""
        if self.error:
            return f"Inbox scan failed: {self.error}"
        parts = [f"{self.scanned} message(s) read"]
        if self.replies:
            parts.append(f"{len(self.replies)} repl{'y' if len(self.replies) == 1 else 'ies'}")
        if self.opt_outs:
            parts.append(f"{len(self.opt_outs)} opt-out(s)")
        if self.auto_replies:
            parts.append(f"{self.auto_replies} automatic")
        if self.from_colleagues:
            parts.append(f"{len(self.from_colleagues)} from a colleague's address")
        if self.unmatched:
            parts.append(f"{len(self.unmatched)} from senders never written to")
        return "Inbox scanned: " + ", ".join(parts)


#: What a company's answer turned out to be.
#:
#: Bilingual because the corpus is: template variant B and follow-up 2 already go
#: out in French, the addresses are `.tn`, and ``AUTO_REPLY_HINTS`` above has
#: carried `absence du bureau` and `réponse automatique` since before this. An
#: English-only matcher would miss most of what comes back.
#:
#: Written as whole phrases rather than keywords, for one reason: a refusal read
#: as interest wastes a morning, and interest read as a refusal loses the job.
#: `entretien` alone is not here - it is also the ordinary word for maintenance,
#: and several companies in this corpus sell exactly that.

#: Either apostrophe. Outlook and most web forms produce U+2019, the curly one,
#: so a French pattern written with the straight quote alone matches almost none
#: of the real mail. Written as an escape rather than the character itself
#: because the two are indistinguishable on screen.
_APOS = "['’]"  # noqa: RUF001 - both apostrophes are the point

REFUSAL_PATTERNS = (
    re.compile(rf"candidature n{_APOS}?a pas [ée]t[ée] retenue", re.IGNORECASE),
    re.compile(r"candidature non retenue", re.IGNORECASE),
    re.compile(r"ne (?:pouvons|donnons) pas (?:donner )?suite", re.IGNORECASE),
    re.compile(r"sans suite \S? ?votre candidature", re.IGNORECASE),
    re.compile(r"ne correspond pas (?:au|\S? ?notre) profil", re.IGNORECASE),
    re.compile(r"\bregret to inform\b", re.IGNORECASE),
    re.compile(r"\bnot (?:able to )?(?:select|proceed)\b", re.IGNORECASE),
    # Bounded to one sentence, and \b so it cannot match "notable" or "nothing".
    re.compile(r"\bunfortunately\b[^.]{0,40}\bnot\b", re.IGNORECASE),
    re.compile(r"\bunsuccessful\b", re.IGNORECASE),
)

#: Polite closure that reads like progress. An unsolicited application has no
#: vacancy behind it, so "we will keep your CV" is usually the end of the
#: conversation - counting it as a step forward is how a pipeline starts
#: flattering its owner.
ON_FILE_PATTERNS = (
    re.compile(r"(?:conservons|garderons|gardons|conserverons) votre", re.IGNORECASE),
    re.compile(r"\bvivier\b", re.IGNORECASE),
    re.compile(r"dans notre base de donn[ée]es", re.IGNORECASE),
    re.compile(r"keep your (?:cv|r[ée]sum[ée]|application|details) on file", re.IGNORECASE),
    re.compile(r"on file for future", re.IGNORECASE),
)

#: Someone is asking for something back. These are the ones worth a morning.
#:
#: `entretien` never appears on its own: it is also the ordinary French word for
#: maintenance, and this corpus contains companies that sell it.
INTEREST_PATTERNS = (
    re.compile(rf"entretien d{_APOS}?embauche", re.IGNORECASE),
    re.compile(rf"(?:pour|fixer|convenir d{_APOS}?un|planifier) un entretien", re.IGNORECASE),
    re.compile(r"vos disponibilit[ée]s", re.IGNORECASE),
    re.compile(r"\bvous rencontrer\b", re.IGNORECASE),
    re.compile(r"\brendez-vous\b", re.IGNORECASE),
    re.compile(r"pouvez-vous (?:nous )?(?:envoyer|transmettre|pr[ée]ciser)", re.IGNORECASE),
    re.compile(r"\bjob interview\b", re.IGNORECASE),
    re.compile(r"(?:schedule|arrange|set up) a (?:call|meeting|chat|interview)", re.IGNORECASE),
    re.compile(r"\bare you available\b", re.IGNORECASE),
    re.compile(r"\bcould you (?:send|share|provide)\b", re.IGNORECASE),
)


def classify_reply(subject: str, headers: dict[str, str], text: str) -> tuple[str, str]:
    """``(kind, why)`` for one reply.

    Order is deliberate. An automatic acknowledgement can quote the whole of our
    message back, so it must be recognised before anything looks for phrases
    inside it. A refusal outranks interest, because a polite "we would like to
    keep in touch, but not for this role" contains both and is a refusal.

    Only the part the person actually typed is searched - the same
    ``_strip_quoted`` the mail commands use - or our own words would classify
    their reply for them.
    """
    automatic = auto_reply_reason(subject, headers, text)
    if automatic:
        return ReplyKind.AUTO.value, automatic

    phrase = opt_out_phrase(text)
    if phrase:
        return ReplyKind.OPT_OUT.value, phrase

    head = subject + "\n" + _strip_quoted(text)
    for patterns, kind in (
        (REFUSAL_PATTERNS, ReplyKind.REFUSAL),
        (ON_FILE_PATTERNS, ReplyKind.ON_FILE),
        (INTEREST_PATTERNS, ReplyKind.INTEREST),
    ):
        for pattern in patterns:
            found = pattern.search(head)
            if found:
                return kind.value, found.group(0)[:255]

    # Not a failure. A reply nobody can label is one a person should read, and
    # it goes to the top of the queue rather than into a counter - which is what
    # happened the one time this mattered.
    return ReplyKind.UNKNOWN.value, ""


def auto_reply_reason(subject: str, headers: dict[str, str], text: str) -> str:
    """Why this looks automatic, or ``""``.

    Returns the reason rather than a bool so a discard can be recorded and
    argued with. A genuine reply classified as an out-of-office used to
    disappear into a counter, which is exactly the case you cannot debug.
    """
    if headers.get("auto-submitted", "").lower().startswith("auto-"):
        return "Auto-Submitted header"
    if headers.get("x-autoreply") or headers.get("x-autorespond"):
        return "X-Autoreply header"
    precedence = headers.get("precedence", "").lower()
    if precedence in ("bulk", "auto_reply", "junk"):
        return f"Precedence: {precedence}"
    haystack = f"{subject}\n{text[:2000]}".lower()
    for hint in AUTO_REPLY_HINTS:
        if hint in haystack:
            return f'the phrase "{hint}"'
    return ""


def is_auto_reply(subject: str, headers: dict[str, str], text: str) -> bool:
    return bool(auto_reply_reason(subject, headers, text))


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


def _store(
    session: Session,
    message: Message,
    recipient: Recipient,
    sender: str,
    subject: str,
    text: str,
    kind: str,
    why: str,
) -> Reply | None:
    """Write the reply down, or ``None`` if it is already written down.

    The mailbox is re-read every fifteen minutes over the same window, so a
    reply is seen many times. ``Message-ID`` is what makes the second and later
    sightings recognisable; when a sender omits one - rare, but it happens with
    web forms - a stable substitute is built from the parts that do not change,
    so the fallback does not file the same message twice either.

    Only mail from an address we actually wrote to is stored. Everything else
    that lands in this mailbox is the owner's own correspondence, and a scan of
    the inbox is not a licence to keep it; unmatched senders are reported by
    address in the scan event, which is enough to notice one without copying
    somebody's private mail into the database.
    """
    message_id = str(message.get("Message-ID", "")).strip()
    if not message_id:
        digest = sha1(f"{sender}|{subject}|{message.get('Date', '')}".encode()).hexdigest()
        message_id = f"<no-id.{digest}@local>"

    existing = session.execute(
        select(Reply).where(Reply.message_id == message_id)
    ).scalars().first()
    if existing is not None:
        return None

    in_reply_to = str(message.get("In-Reply-To", "")).strip()
    send, matched_by = _answered_send(
        session, recipient, in_reply_to, str(message.get("References", ""))
    )

    reply = Reply(
        recipient_id=recipient.id,
        send_id=send.id if send else None,
        matched_by=matched_by,
        from_email=sender[:320],
        message_id=message_id[:998],
        in_reply_to=in_reply_to[:998],
        subject=subject[:2000],
        # Quoted history removed: it is our own message coming back, it is the
        # bulk of the bytes, and keeping it would mean every reply stores a copy
        # of the mail merge.
        body=_strip_quoted(text)[:20000],
        kind=kind,
        kind_reason=why[:255],
        received_at=_received_at(message),
    )
    session.add(reply)
    session.flush()
    return reply


#: How ``Reply.send_id`` was arrived at. The first two are the reply telling us;
#: the third is us guessing.
BY_IN_REPLY_TO, BY_REFERENCES, BY_RECENT = "in_reply_to", "references", "recent"

_MESSAGE_ID_RE = re.compile(r"<[^<>@\s]+@[^<>\s]+>")


def _answered_send(
    session: Session, recipient: Recipient, in_reply_to: str, references: str
) -> tuple[Send | None, str]:
    """The message this reply answers, and how confidently we know it.

    ``In-Reply-To`` names the message being answered, and every mail client sets
    it. It was read into ``Reply.in_reply_to`` from the day the replies table
    existed and compared against nothing, because sends did not record the id
    they went out with - so the answer was always "the most recent thing we sent
    them", which credits the follow-up for a reply to the initial message. Every
    per-template and per-step figure inherited that.

    ``References`` is the fallback because a few clients thread on it alone, and
    a forwarded-then-answered message can carry the original there while
    ``In-Reply-To`` names the forward. Searched newest-first: the last id in the
    chain is the message most recently replied to.

    Recency remains as the last resort. It is what this always did, it is right
    far more often than not, and losing the attribution entirely would be worse
    than labelling it a guess - which is what ``matched_by`` is for.
    """

    def by_id(message_id: str) -> Send | None:
        if not message_id:
            return None
        return session.execute(
            select(Send).where(
                Send.recipient_id == recipient.id,
                Send.message_id == message_id,
                Send.status == SendStatus.SENT.value,
            )
        ).scalars().first()

    exact = by_id(in_reply_to.strip())
    if exact is not None:
        return exact, BY_IN_REPLY_TO

    for candidate in reversed(_MESSAGE_ID_RE.findall(references or "")):
        found = by_id(candidate)
        if found is not None:
            return found, BY_REFERENCES

    recent = session.execute(
        select(Send)
        .where(Send.recipient_id == recipient.id, Send.status == SendStatus.SENT.value)
        .order_by(Send.sent_at.desc())
    ).scalars().first()
    return recent, BY_RECENT if recent is not None else ""


def _received_at(message: Message, settings: Settings | None = None) -> datetime:
    """The message's own Date, falling back to now - in **local** wall-clock.

    From the header rather than the clock, for the same reason the reconciler
    takes it from the header: a reply read three days late did not arrive today,
    and stamping it now would put it out of order with the send it answers.

    Local, because every other timestamp in this schema is. This used to convert
    to UTC and drop the offset, while `Send.sent_at` stores local wall-clock via
    `models._now` - two time bases in one column type, and the column gives no
    hint which. Every send-to-reply duration was therefore wrong by the offset,
    which on Africa/Tunis is a full hour: an auto-reply that arrived in seconds
    measured as **minus one hour**, and the replies list on the dashboard has
    been an hour out since the day it shipped.

    Naive on purpose, matching `models._now`. The column is `DateTime` without a
    timezone, so an aware value would be silently truncated on the way in - the
    exact silence that hid this.
    """
    zone = (settings or get_settings()).timezone
    raw = str(message.get("Date", "")).strip()
    if raw:
        try:
            parsed = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            parsed = None
        if parsed is not None:
            # A `Date` header without an offset is already local by convention,
            # and `astimezone` on a naive value would assume the *process*
            # timezone rather than the configured one.
            if parsed.tzinfo is None:
                return parsed
            return parsed.astimezone(zone).replace(tzinfo=None)
    return datetime.now(zone).replace(tzinfo=None)


#: Nothing older than this is searched, however long the gap.  A database whose
#: events have been pruned would otherwise ask Gmail for every message since the
#: account was opened, and the answer to that is not worth the wait.
MAX_LOOKBACK_DAYS = 90


def _lookback_days(session: Session, settings: Settings) -> int:
    """How far back to search, widened to cover the gap since the last good scan.

    ``search_since`` always looked back exactly seven days from now, which is
    right while the scanner is running and wrong the moment it stops. IMAP has
    already been unreachable once here; if it stays unreachable for eight days,
    day one is never searched by anything, ever, and a reply that arrived in it
    is lost rather than late.

    Widening is cheap because ``_store`` deduplicates on ``Message-ID``: a bigger
    window costs some IMAP time and cannot produce a second notification for a
    message already seen.
    """
    last = last_event(session, "inbox.scanned", levels=("info", DEBUG))
    if last is None:
        # Never scanned successfully. On a fresh install there is nothing older
        # to find - no sends means no replies - so the default window is right,
        # and reaching back three months to prove it is not.
        return LOOKBACK_DAYS
    now = datetime.now(settings.timezone).replace(tzinfo=None)
    gap = (now - last).days + 1        # +1: IMAP's SEARCH has day granularity
    return max(LOOKBACK_DAYS, min(gap, MAX_LOOKBACK_DAYS))


def _colleague_at_same_domain(session: Session, sender: str) -> Recipient | None:
    """The recipient we wrote to at this sender's company, if there is one.

    We write to ``job@`` and a person answers from their own address. That reply
    used to be dropped on the floor: no row, no notification, nothing but an
    address in an event payload - and ``Reply.recipient_id`` is nullable
    precisely because the model already said these must be kept.

    Guarded by ``is_consumer_domain`` because the extracted list contains
    consumer addresses. Without it, one scraped ``gmail.com`` recipient would
    turn every personal message in this mailbox into a company reply.
    """
    domain = sender.rpartition("@")[2]
    if not domain or is_consumer_domain(domain):
        return None
    return (
        session.execute(
            select(Recipient)
            .join(Send, Send.recipient_id == Recipient.id)
            .where(Recipient.domain == domain, Send.status == SendStatus.SENT.value)
        )
        .scalars()
        .first()
    )


def scan_replies(session: Session, settings: Settings) -> ReplyReport:
    report = ReplyReport()
    if not settings.imap_enabled:
        report.error = "IMAP disabled"
        return report


    try:
        with mailbox(settings) as connection:
            for uid in search_since(connection, "ALL", days=_lookback_days(session, settings)):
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
                    # Somebody else at a company we did write to. We mail `job@`
                    # or `rh@` and a person answers from their own address; the
                    # exact-address join called that a stranger and dropped it.
                    recipient = _colleague_at_same_domain(session, sender)
                    if recipient is not None:
                        report.from_colleagues.append(sender)
                if recipient is None:
                    # Recorded, not dropped: a reply from an address we never
                    # wrote to is usually ordinary mail, but occasionally it is
                    # someone answering from a different address - and that is
                    # unanswerable unless it is written down.
                    report.unmatched.append(sender)
                    continue

                subject = subject_of(message)
                headers = {k.lower(): str(v) for k, v in message.items()}
                text = body_text(message)

                # Stored before it is judged. The old order classified first and
                # dropped anything automatic on the spot, so the one message that
                # was misread left nothing behind to disagree with - not the
                # text, not the reason, not even the fact that it arrived.
                kind, why = classify_reply(subject, headers, text)
                reply = _store(session, message, recipient, sender, subject, text, kind, why)
                if reply is None:
                    continue        # already stored on an earlier pass

                if kind == ReplyKind.AUTO.value:
                    report.auto_replies += 1
                    report.discarded.append({"email": sender, "reason": why})
                    # Told about, not silenced.  This used to `continue` before
                    # reaching the notification, so an application acknowledgement
                    # carrying an `Auto-Submitted` header was filed and never
                    # mentioned - the company had answered and nothing said so.
                    # It still does not mark the recipient replied or cancel the
                    # follow-ups below: a robot confirming receipt is worth
                    # hearing about and is not a reason to stop writing.
                    report.replies.append(sender)
                    continue

                phrase = why if kind == ReplyKind.OPT_OUT.value else ""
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

                # Outside the status check on purpose.  Inside it, a company was
                # announced exactly once ever: the second message from someone
                # already marked `replied` - the follow-up to their own reply,
                # the answer that finally names a date - was stored in silence.
                report.replies.append(sender)
                if recipient.status != RecipientStatus.REPLIED.value:
                    recipient.status = RecipientStatus.REPLIED.value
                    followups.cancel_for(session, recipient.id, "replied")
    except ImapError as exc:
        # Recorded, not only logged. A scan that cannot reach the mailbox is the
        # single most likely reason a reply never registered, and returning here
        # without an event left that invisible - which is the whole blind spot.
        report.error = str(exc)
        log.warning("inbox.reply_scan_failed", error=str(exc))
        record_event(
            session, "inbox.scanned", report.summary(), level="high", payload=report.as_dict()
        )
        session.flush()
        return report

    # Every pass, not only the ones that found something. Without this there
    # was no way to tell a scanner that had run and matched nothing from one
    # that had never run - and the dashboard's "last inbox scan" read the last
    # reply *found*, so with no replies it claimed the inbox was never read.
    #
    # A pass that found nothing is recorded at DEBUG, which is what keeps it out
    # of the activity feed. Four an hour, forever, against fifteen visible rows:
    # a reply notice was buried inside four hours, which is how a reply that had
    # been recorded became one nobody could find. The event itself has to keep
    # being written or `last_inbox_scan` goes back to lying.
    record_event(
        session,
        "inbox.scanned",
        report.summary(),
        level="high" if report.error else "info" if report.found_something else DEBUG,
        payload=report.as_dict(),
    )
    for entry in report.discarded:
        record_event(
            session,
            "reply.discarded",
            f"Reply from {entry['email']} looks automatic ({entry['reason']}) - "
            "follow-ups continue",
            payload=entry,
        )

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
