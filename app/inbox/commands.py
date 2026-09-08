"""Pausing or stopping a campaign by replying to its notification.

The console is bound to loopback, so away from the machine the "campaign
started" email is the only thing that reaches you - and it was a dead end.
Replying to it now works.

**Direction is the security design.** ``pause`` and ``stop`` are fail-safe: the
worst a forged command can do is stop your mail going out. ``resume`` and
``approve`` are the opposite - they start mail to strangers, and they re-run the
approval gates - so they stay in the console where those gates live. Putting the
one command that starts sending onto a channel authenticated by a mail header
would undo the protection the gates exist for.

Authentication is the ``Message-ID``. The worker chooses a random one for the
start notification and records it; a reply's ``In-Reply-To`` names it. A forger
would have to guess ``make_msgid``'s random token, not merely spoof a ``From``.

This reads exactly the mail ``scan_replies`` throws away - ``is_own_mail`` is
true for anything from our own address - so a command can never be confused with
a company's reply, and a company's reply can never be read as a command.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.message import Message
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.campaigns import service
from app.db.models import Campaign, Event
from app.db.repositories import (
    campaign_outcome,
    campaigns_overview,
    record_event,
    running_campaign,
)
from app.inbox.client import (
    ImapError,
    body_text,
    fetch,
    is_own_mail,
    mailbox,
    search_since,
    spoofing_suspected,
)
from app.inbox.replies import _strip_quoted
from app.logging import get_logger
from app.notify import compose
from app.notify.message import send_reply
from app.settings import Settings

log = get_logger(__name__)

#: Only these. Anything that starts sending stays in the console.
COMMANDS = ("pause", "stop")

#: Deliberately refused rather than ignored, so a reply saying "resume" gets an
#: answer in the log instead of silence that looks like a bug.
REFUSED = ("resume", "start", "approve", "send")

_FIRST_WORD = re.compile(r"[a-z]+")


@dataclass(slots=True)
class CommandReport:
    scanned: int = 0
    applied: list[dict[str, str]] = field(default_factory=list)
    refused: list[dict[str, str]] = field(default_factory=list)
    #: Commands answered in the thread. Separate from `applied` because most
    #: commands now *answer* without changing anything - `stats` and `help` are
    #: the common case and neither is an action.
    answered: list[dict[str, str]] = field(default_factory=list)
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "applied": self.applied,
            "refused": self.refused,
            "answered": self.answered,
            "error": self.error,
        }

    def summary(self) -> str:
        if self.error:
            return f"Command scan failed: {self.error}"
        if not self.applied and not self.refused:
            return "No commands in the mailbox"
        parts = []
        if self.applied:
            parts.append(", ".join(f"{a['command']} #{a['campaign_id']}" for a in self.applied))
        if self.refused:
            parts.append(f"{len(self.refused)} refused")
        return "Mail commands: " + "; ".join(parts)


def command_word(text: str) -> str:
    """The first word of what was actually typed, or ``""``.

    Read from the unquoted part only. Our own notification says *"Reply 'pause'
    or 'stop'"*, and every reply quotes it, so scanning the whole body would
    make every reply look like a command.
    """
    head = _strip_quoted(text).strip().lower()
    match = _FIRST_WORD.search(head)
    return match.group(0) if match else ""


#: How long a thread stays a valid key.  Every token ever issued used to work
#: for ever, which makes an old thread a permanent one. A fresh control thread
#: arrives on every start, so there is always a live one to reply to.
TOKEN_LIFETIME = timedelta(days=30)


def _tokens(session: Session, now: datetime | None = None) -> dict[str, int | None]:
    """Message-ID -> campaign, for the tokens still in date.

    The value is ``None`` for the control thread, which is not about any one
    campaign: it is the thread ``stats`` and ``help`` are asked from, and the one
    a command names its campaign in. Every token used to be bound to a campaign,
    so there was nowhere to ask a question that was not about one.
    """
    cutoff = (now or datetime.now()) - TOKEN_LIFETIME
    tokens: dict[str, int | None] = {}
    for event in session.execute(
        select(Event).where(
            Event.kind == "notify.command_token", Event.ts >= cutoff
        )
    ).scalars():
        payload = event.payload or {}
        message_id = payload.get("message_id")
        if not message_id:
            continue
        campaign_id = payload.get("campaign_id")
        tokens[str(message_id)] = int(campaign_id) if campaign_id else None
    return tokens


def _handled(session: Session) -> set[str]:
    """Replies already dealt with, so a command is not re-run on every scan.

    ``command.answered`` belongs here as much as the other two. Most commands
    now *answer* without changing anything - `stats` is the common case - and a
    reply that is answered but not recorded as handled is answered again every
    two minutes, for ever.
    """
    done: set[str] = set()
    for event in session.execute(
        select(Event).where(
            Event.kind.in_(("command.applied", "command.refused", "command.answered"))
        )
    ).scalars():
        reply_id = (event.payload or {}).get("reply_id")
        if reply_id:
            done.add(str(reply_id))
    return done


def _referenced(message: Message) -> list[str]:
    """Every message id this reply points at."""
    raw = f"{message.get('In-Reply-To', '')} {message.get('References', '')}"
    return re.findall(r"<[^>]+>", raw)


def scan_commands(session: Session, settings: Settings) -> CommandReport:
    """Read replies to our own notifications and obey the safe ones."""
    report = CommandReport()
    if not settings.imap_enabled:
        report.error = "IMAP disabled"
        return report

    tokens = _tokens(session)
    handled = _handled(session)
    if not tokens:
        # Nothing has been sent that can be replied to yet.
        return report

    try:
        with mailbox(settings) as connection:
            for uid in search_since(connection, "ALL"):
                message = fetch(connection, uid)
                # Only our own address, which is what `scan_replies` discards -
                # so the two passes can never read the same message.
                if message is None or not is_own_mail(message, settings):
                    continue
                if message.get("X-Mailer-Notification"):
                    continue  # our own outgoing alert, not a reply to one

                reply_id = str(message.get("Message-ID", "")).strip()
                if not reply_id or reply_id in handled:
                    continue

                # The first of the three factors that authenticate a command.
                # A `From` header is trivially forged; a message that arrived
                # from outside cannot avoid being stamped by our own MX.
                spoofed = spoofing_suspected(message)
                if spoofed:
                    log.warning("commands.rejected_unauthenticated",
                                reply_id=reply_id, reason=spoofed)
                    _refuse(session, report, reply_id, "?",
                            f"the message failed authentication ({spoofed})")
                    continue

                report.scanned += 1
                references = _referenced(message)
                if not any(ref in tokens for ref in references):
                    # Ordinary mail to yourself, not an answer to us. Recorded so
                    # `_handled` stops it being reconsidered every two minutes.
                    _refuse(session, report, reply_id, "?",
                            "it is not a reply to one of my messages")
                    continue

                # `None` for the control thread, which is about no campaign.
                thread_campaign = next(
                    (tokens[ref] for ref in references if ref in tokens), None
                )
                _obey(
                    session, report, settings, message, reply_id,
                    body_text(message), thread_campaign,
                )
    except ImapError as exc:
        report.error = str(exc)
        log.warning("commands.scan_failed", error=str(exc))

    session.flush()
    return report


def _parse(text: str) -> tuple[str, str]:
    """``(word, rest)`` from what you actually typed.

    Only the unquoted part: every reply quotes our message back, and ours says
    *"Reply 'pause' or 'stop'"*, so reading the whole body would find a command
    in every reply ever sent.
    """
    head = _strip_quoted(text).strip()
    # One line. A reply with a paragraph under it is a note to yourself, not a
    # command with an essay attached.
    first_line = next((ln.strip() for ln in head.splitlines() if ln.strip()), "")
    match = _FIRST_WORD.search(first_line.lower())
    if not match:
        return "", ""
    word = match.group(0)
    return word, first_line[match.end():].strip(" :,-").strip()


def _resolve(session: Session, name: str, thread_campaign: int | None) -> tuple[
    Campaign | None, str
]:
    """The campaign a command means, or why it cannot be told.

    In order: the name you typed, the campaign this thread is about, the one
    campaign running. Anything else is refused *with the names it knows*, because
    a refusal that does not say what would have worked is a dead end.
    """
    campaigns = list(session.execute(select(Campaign)).scalars())
    if name:
        wanted = name.strip().lower()
        exact = [c for c in campaigns if c.name.lower() == wanted]
        if len(exact) == 1:
            return exact[0], ""
        partial = [c for c in campaigns if wanted in c.name.lower()]
        if len(partial) == 1:
            return partial[0], ""
        if len(partial) > 1:
            listed = ", ".join(f"{c.name} (#{c.id})" for c in partial[:6])
            return None, f"“{name}” matches more than one campaign: {listed}"
        return None, f"I have no campaign called “{name}”"

    if thread_campaign is not None:
        found = session.get(Campaign, thread_campaign)
        if found is None:
            return None, "the campaign this thread was about no longer exists"
        return found, ""

    running = running_campaign(session)
    if running is not None:
        return running, ""
    return None, "no campaign is running, so tell me which one you mean"


def _obey(
    session: Session,
    report: CommandReport,
    settings: Settings,
    message: Message,
    reply_id: str,
    body: str,
    thread_campaign: int | None,
) -> None:
    """Read one command and answer it, whatever the outcome.

    Every branch produces a reply. A refused command used to write an event
    nobody reads, which on a channel whose whole point is that you are away from
    the screen is indistinguishable from the message never arriving.
    """
    word, rest = _parse(body)
    answer: Any

    if not word:
        return  # an empty reply is not a command; say nothing rather than nag

    if word == "help":
        _answer(session, report, settings, message, reply_id, word, compose.command_help())
        return

    if word == "stats":
        if rest:
            campaign, why = _resolve(session, rest, thread_campaign)
            answer = (
                compose.campaign_stats(campaign_outcome(session, campaign.id))
                if campaign is not None
                else compose.command_refused(why, known=_names(session))
            )
        else:
            answer = compose.stats_overview(campaigns_overview(session))
        _answer(session, report, settings, message, reply_id, word, answer)
        return

    if word in REFUSED:
        reason = (
            f"“{word}” would start sending, and that stays in the console behind "
            "the approval gates."
        )
        _answer(session, report, settings, message, reply_id, word,
                compose.command_refused(reason))
        # Recorded as well as answered: the refusal is part of the audit trail
        # that says what this channel was asked to do, and the screen reads it.
        _refuse(session, report, reply_id, word, reason)
        return

    if word in COMMANDS:
        # "Stop please" and "pause it" are how people actually write. Words after
        # the command are read as a campaign name only when they *are* one;
        # otherwise they are politeness and the thread says which campaign is
        # meant. The confirmation names what was acted on, which is the check
        # that matters - you find out immediately, in the same thread.
        campaign, why = _resolve(session, rest, thread_campaign)
        if campaign is None and rest:
            campaign, why = _resolve(session, "", thread_campaign)
        if campaign is None:
            _answer(session, report, settings, message, reply_id, word,
                    compose.command_refused(why, known=_names(session)))
            return
        _apply(session, report, settings, message, reply_id, word, campaign)
        return

    # Not a command - so it may be a campaign name. Read-only by construction:
    # the only thing a bare word can produce is a stats reply, which is what
    # makes accepting arbitrary words safe.
    campaign, why = _resolve(session, f"{word} {rest}".strip(), thread_campaign)
    _answer(
        session, report, settings, message, reply_id, word,
        compose.campaign_stats(campaign_outcome(session, campaign.id))
        if campaign is not None
        else compose.command_refused(why, known=_names(session)),
    )


def _names(session: Session) -> list[str]:
    return [c.name for c in session.execute(
        select(Campaign).order_by(Campaign.id.desc())
    ).scalars()]


def _answer(
    session: Session,
    report: CommandReport,
    settings: Settings,
    message: Message,
    reply_id: str,
    word: str,
    answer: Any,
) -> None:
    """Send the reply into the same conversation, and record that we did.

    ``In-Reply-To`` and ``References`` are what make it land in the thread you
    asked from rather than as a new email at the top of the inbox - which is the
    difference between a conversation and a notification you have to go and
    match up yourself.
    """
    sent = send_reply(settings, answer, to_message=message)
    report.answered.append({"reply_id": reply_id, "command": word, "sent": str(sent)})
    record_event(
        session,
        "command.answered",
        f"Answered “{word}” in the thread",
        payload={"reply_id": reply_id, "command": word, "delivered": sent},
    )


def _apply(
    session: Session,
    report: CommandReport,
    settings: Settings,
    message: Message,
    reply_id: str,
    word: str,
    campaign: Campaign,
) -> None:
    campaign_id = campaign.id
    name = campaign.name
    try:
        if word == "pause":
            service.pause(session, campaign, "")
        else:
            service.stop(session, campaign)
    except service.CampaignError as exc:
        _answer(session, report, settings, message, reply_id, word,
                compose.command_refused(str(exc)))
        _refuse(session, report, reply_id, word, str(exc))
        return

    # Answered in the thread, not announced as a new message. A confirmation you
    # have to go and find is barely a confirmation.
    _answer(session, report, settings, message, reply_id, word,
            compose.command_applied(word, name, campaign.state))
    report.applied.append({"reply_id": reply_id, "command": word, "campaign_id": str(campaign_id)})
    record_event(
        session,
        "command.applied",
        f"Campaign #{campaign_id} {word}d by email",
        level="high",
        payload={"reply_id": reply_id, "command": word, "campaign_id": campaign_id},
    )


def _refuse(
    session: Session, report: CommandReport, reply_id: str, word: str, reason: str
) -> None:
    """Recorded, not dropped.

    A command that quietly does nothing is indistinguishable from one that was
    never delivered, and this channel is used from a phone where there is
    nothing else to look at.
    """
    report.refused.append({"reply_id": reply_id, "command": word, "reason": reason})
    record_event(
        session,
        "command.refused",
        f"Ignored an emailed '{word}': {reason}",
        level="high",
        payload={"reply_id": reply_id, "command": word, "reason": reason},
    )
