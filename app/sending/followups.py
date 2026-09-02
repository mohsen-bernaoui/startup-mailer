"""Follow-up sequences.

Two follow-ups, at +7 and +21 days by default, cancelled the moment a reply
arrives.  This is the highest-value part of the sending side: most applications
get no answer to the first message, and without reply detection there is no way
to tell a campaign that is working from one that is not.

Follow-ups count against the same daily allowance as new mail, so turning them
on does not quietly double the day's volume.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Followup, Recipient, RecipientStatus
from app.settings import Settings


def schedule_for(
    session: Session,
    recipient_id: int,
    campaign_id: int | None,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> int:
    """Queue the follow-up steps for a recipient that was just mailed."""
    if not settings.followup_enabled:
        return 0
    now = now or datetime.now()
    created = 0
    for step, offset in enumerate(settings.followup_offsets(), start=1):
        exists = (
            session.execute(
                select(Followup).where(
                    Followup.recipient_id == recipient_id, Followup.step == step
                )
            )
            .scalars()
            .first()
        )
        if exists is not None:
            continue
        session.add(
            Followup(
                recipient_id=recipient_id,
                campaign_id=campaign_id,
                step=step,
                due_at=now + timedelta(days=offset),
            )
        )
        created += 1
    session.flush()
    return created


def cancel_for(session: Session, recipient_id: int, reason: str) -> int:
    """Stop all pending follow-ups for a recipient.

    Called when they reply, bounce, or are blocked.  Writing to someone who
    already answered is the most embarrassing failure mode this system has, so
    cancellation is unconditional and immediate.
    """
    pending = session.execute(
        select(Followup).where(
            Followup.recipient_id == recipient_id,
            Followup.sent_at.is_(None),
            Followup.cancelled_at.is_(None),
        )
    ).scalars()
    count = 0
    for followup in pending:
        followup.cancelled_at = datetime.now()
        followup.cancel_reason = reason
        count += 1
    session.flush()
    return count


def cancel_for_unreachable(session: Session) -> int:
    """Sweep: cancel follow-ups for anyone who has since replied or bounced.

    A safety net for state changes that happened outside the normal path - a
    manual block, an imported suppression list - so nothing slips through.
    """
    unreachable = (
        RecipientStatus.REPLIED.value,
        RecipientStatus.BOUNCED.value,
        RecipientStatus.BLOCKED.value,
    )
    rows = session.execute(
        select(Followup)
        .join(Recipient, Followup.recipient_id == Recipient.id)
        .where(
            Followup.sent_at.is_(None),
            Followup.cancelled_at.is_(None),
            Recipient.status.in_(unreachable),
        )
    ).scalars()
    count = 0
    for followup in rows:
        followup.cancelled_at = datetime.now()
        followup.cancel_reason = "recipient unreachable"
        count += 1
    session.flush()
    return count
