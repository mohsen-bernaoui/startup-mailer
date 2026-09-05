"""Compare what actually left the account against what the send log records.

There used to be a window in which a message could be delivered and never
written down: the campaign path handed the message to Gmail and committed only
when the tick ended, so a process killed in between rolled the whole transaction
back.  The claim in ``_deliver`` closes it going forward, but it says nothing
about messages already sent under the old behaviour.

Nothing inside the database can find those.  The rollback was atomic, so the
database is left perfectly self-consistent and simply *missing* a message - no
orphan row, no mismatched count, nothing to detect.  The only record that the
message existed is in the mailbox's own Sent folder.

So this reads that folder and reports every message that left without a ``Send``
row.  Repairing writes the row that should have been written, which is what arms
``one_send_per_recipient_step`` and what keeps the person out of every future
selection.  Report by default: silently marking hundreds of people as contacted
would be a worse failure than the one being fixed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import QueueEntry, QueueState, Recipient, RecipientStatus, Send, SendStatus
from app.db.repositories import next_send_step, record_event
from app.inbox.client import (
    ImapError,
    fetch,
    mailbox,
    search_since,
    sent_folder,
    subject_of,
)
from app.logging import get_logger
from app.settings import NOTIFICATION_HEADER, Settings

log = get_logger(__name__)

#: Far enough back to cover any campaign this application has run.  The Sent
#: folder is small - it holds only what we sent - so a wide window is cheap.
LOOKBACK_DAYS = 90


@dataclass(slots=True)
class Unrecorded:
    email: str
    sent_at: datetime
    subject: str


@dataclass(slots=True)
class ReconcileReport:
    scanned: int = 0
    #: Delivered, and present in the send log.  The expected case.
    matched: int = 0
    #: Delivered with no ``Send`` row: someone who would be written to twice.
    unrecorded: list[Unrecorded] = field(default_factory=list)
    #: Sent to an address that is not in the recipients table - a self-test, a
    #: notification, or ordinary mail from this account.
    not_a_recipient: int = 0
    repaired: list[str] = field(default_factory=list)
    applied: bool = False
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "matched": self.matched,
            "unrecorded": [
                {"email": u.email, "sent_at": u.sent_at.isoformat(timespec="seconds"),
                 "subject": u.subject}
                for u in self.unrecorded
            ],
            "not_a_recipient": self.not_a_recipient,
            "repaired": self.repaired,
            "applied": self.applied,
            "error": self.error,
        }

    def summary(self) -> str:
        if self.error:
            return f"Reconciliation failed: {self.error}"
        if not self.unrecorded:
            return (
                f"Sent folder reconciled: {self.scanned} message(s) read, "
                f"{self.matched} already recorded, nothing missing"
            )
        verb = "recorded" if self.applied else "found"
        return (
            f"Sent folder reconciled: {len(self.unrecorded)} message(s) {verb} that were "
            f"delivered but never written to the send log"
        )


def _sent_at(message: Message) -> datetime:
    """The moment it actually left, from the message rather than from now.

    A repair stamped with today's date would make the send log say a campaign
    ran on the day it was reconciled.
    """
    raw = message.get("Date")
    if raw:
        try:
            return parsedate_to_datetime(str(raw)).replace(tzinfo=None)
        except (TypeError, ValueError):
            pass
    return datetime.now()


def reconcile(session: Session, settings: Settings, *, apply: bool = False) -> ReconcileReport:
    """Find - and optionally record - messages delivered but never logged."""
    report = ReconcileReport(applied=apply)
    if not settings.imap_enabled:
        report.error = "IMAP disabled"
        return report

    try:
        with mailbox(settings) as connection:
            folder = sent_folder(connection)
            connection.select(f'"{folder}"', readonly=True)
            log.info("reconcile.folder", folder=folder)

            for uid in search_since(connection, "ALL", days=LOOKBACK_DAYS):
                message = fetch(connection, uid)
                if message is None:
                    continue
                # `is_own_mail` is wrong here and would skip everything: in the
                # Sent folder *every* message is from us - that is what makes it
                # Sent. The header is the discriminator, and it covers both
                # things that legitimately live here and are not campaign mail:
                # notifications, and template self-tests.
                if message.get(NOTIFICATION_HEADER):
                    continue
                report.scanned += 1

                address = parseaddr(str(message.get("To", "")))[1].strip().lower()
                if not address:
                    continue

                recipient = session.execute(
                    select(Recipient).where(Recipient.email == address)
                ).scalars().first()
                if recipient is None:
                    # A self-test to a mock address, or ordinary mail from this
                    # account.  Not something this campaign ever owed a row.
                    report.not_a_recipient += 1
                    continue

                already = session.execute(
                    select(Send.id).where(
                        Send.recipient_id == recipient.id,
                        Send.status == SendStatus.SENT.value,
                    )
                ).scalars().first()
                if already is not None:
                    report.matched += 1
                    continue

                report.unrecorded.append(
                    Unrecorded(
                        email=address,
                        sent_at=_sent_at(message),
                        subject=subject_of(message)[:120],
                    )
                )
                if apply:
                    _record(session, recipient, report.unrecorded[-1])
                    report.repaired.append(address)
    except ImapError as exc:
        report.error = str(exc)
        log.warning("reconcile.failed", error=str(exc))

    record_event(
        session,
        "inbox.reconciled",
        report.summary(),
        level="high" if (report.unrecorded or report.error) else "info",
        payload=report.as_dict(),
    )
    session.flush()
    return report


def _record(session: Session, recipient: Recipient, found: Unrecorded) -> None:
    """Write the row that should have been written when the message went out.

    The ``Send`` row is the half that arms ``one_send_per_recipient_step``; the
    recipient status is the half that removes them from every future selection,
    because ``resolve_selection`` filters on status rather than on send history.
    Writing one without the other leaves the person reachable.
    """
    savepoint = session.begin_nested()
    session.add(
        Send(
            recipient_id=recipient.id,
            campaign_id=None,
            template_id=None,
            step=next_send_step(session, recipient.id),
            status=SendStatus.SENT.value,
            smtp_response="reconciled from Sent folder - delivered but not recorded",
            sent_at=found.sent_at,
        )
    )
    try:
        savepoint.commit()
    except IntegrityError:
        # Already recorded after all; the row is what matters, not who wrote it.
        savepoint.rollback()
        return

    recipient.status = RecipientStatus.SENT.value
    # Any queue entry still offering this person is now wrong.
    for entry in session.execute(
        select(QueueEntry).where(
            QueueEntry.recipient_id == recipient.id,
            QueueEntry.state == QueueState.PENDING.value,
        )
    ).scalars():
        # `skipped`, not `sent`: this campaign did not send it. `sent` would
        # inflate the campaign's own count - a campaign that sent five would
        # report seven - and `skipped` is already the worker's word for "not
        # sent because they had been contacted".
        entry.state = QueueState.SKIPPED.value
        entry.note = "already contacted before this list was built (reconciled)"
        entry.processed_at = datetime.now()
