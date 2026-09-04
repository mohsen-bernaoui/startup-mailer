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
from email.message import Message
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.campaigns import service
from app.db.models import Campaign, Event
from app.db.repositories import record_event
from app.inbox.client import ImapError, body_text, fetch, is_own_mail, mailbox, search_since
from app.inbox.replies import _strip_quoted
from app.logging import get_logger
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
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "applied": self.applied,
            "refused": self.refused,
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


def _tokens(session: Session) -> dict[str, int]:
    """Message-ID -> campaign, from the ids the worker recorded when it sent."""
    tokens: dict[str, int] = {}
    for event in session.execute(
        select(Event).where(Event.kind == "notify.command_token")
    ).scalars():
        payload = event.payload or {}
        message_id, campaign_id = payload.get("message_id"), payload.get("campaign_id")
        if message_id and campaign_id:
            tokens[str(message_id)] = int(campaign_id)
    return tokens


def _handled(session: Session) -> set[str]:
    """Replies already acted on, so a command is not re-run on every scan."""
    done: set[str] = set()
    for event in session.execute(
        select(Event).where(Event.kind.in_(("command.applied", "command.refused")))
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
                report.scanned += 1

                word = command_word(body_text(message))
                if word not in COMMANDS and word not in REFUSED:
                    continue

                campaign_id = next(
                    (tokens[ref] for ref in _referenced(message) if ref in tokens), None
                )
                if campaign_id is None:
                    _refuse(session, report, reply_id, word,
                            "it is not a reply to a campaign notification")
                    continue
                if word in REFUSED:
                    _refuse(session, report, reply_id, word,
                            f"'{word}' would start sending, and that stays in the console "
                            "behind the approval gates")
                    continue

                _apply(session, report, reply_id, word, campaign_id, settings)
    except ImapError as exc:
        report.error = str(exc)
        log.warning("commands.scan_failed", error=str(exc))

    session.flush()
    return report


def _apply(
    session: Session,
    report: CommandReport,
    reply_id: str,
    word: str,
    campaign_id: int,
    settings: Settings,
) -> None:
    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        _refuse(session, report, reply_id, word, f"campaign {campaign_id} no longer exists")
        return
    try:
        if word == "pause":
            service.pause(session, campaign, "")
        else:
            service.stop(session, campaign)
    except service.CampaignError as exc:
        _refuse(session, report, reply_id, word, str(exc))
        return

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
