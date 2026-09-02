"""Build the reviewable send queue.

Materialising is the step that turns "every clean address in this file" into a
numbered list of exactly who gets mailed, in what order.  You approve *that* -
not the filter - so there is no gap between what was agreed and what goes out.

Re-materialising is safe and idempotent: pending entries are rebuilt, and
anything already sent, failed or skipped is left untouched.
"""

from __future__ import annotations

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.campaigns.selection import SelectionSummary, resolve_selection
from app.db.models import (
    Campaign,
    QueueEntry,
    QueueState,
    Recipient,
    RecipientStatus,
    Template,
)


def materialize(
    session: Session,
    campaign: Campaign,
    *,
    include_suspect: bool = False,
    per_domain_cap: int | None = None,
    one_per_domain: bool = False,
    limit: int | None = None,
) -> tuple[int, SelectionSummary]:
    """Rebuild the pending queue.  Returns ``(queued, summary)``."""
    recipients, summary = resolve_selection(
        session,
        campaign,
        include_suspect=include_suspect,
        per_domain_cap=per_domain_cap,
        one_per_domain=one_per_domain,
    )

    settled = set(
        session.execute(
            select(QueueEntry.recipient_id).where(
                QueueEntry.campaign_id == campaign.id,
                QueueEntry.state != QueueState.PENDING.value,
            )
        ).scalars()
    )

    session.execute(
        delete(QueueEntry).where(
            QueueEntry.campaign_id == campaign.id,
            QueueEntry.state == QueueState.PENDING.value,
        )
    )
    session.flush()

    # Numbering continues past the settled entries rather than restarting at
    # zero, so the review screen never shows two rows with the same position.
    highest = session.execute(
        select(func.max(QueueEntry.position)).where(QueueEntry.campaign_id == campaign.id)
    ).scalar()
    position = (highest + 1) if highest is not None else 0

    # Variants are assigned round-robin here, at the moment the send list is
    # fixed, so the A/B split is visible in the queue you approve rather than
    # decided invisibly at send time.
    variants = _variants(session, campaign)

    queued = 0
    for recipient in recipients:
        if recipient.id in settled:
            continue
        if limit is not None and queued >= limit:
            break
        session.add(
            QueueEntry(
                campaign_id=campaign.id,
                recipient_id=recipient.id,
                template_id=variants[queued % len(variants)] if variants else None,
                position=position,
                state=QueueState.PENDING.value,
            )
        )
        position += 1
        queued += 1

    session.flush()
    return queued, summary


def _variants(session: Session, campaign: Campaign) -> list[int]:
    """Template ids to rotate through.

    A campaign pinned to one template uses only that one; otherwise every active
    initial template takes a turn, which is what makes the per-variant reply rate
    on the Stats page mean anything.
    """
    if not campaign.ab_test:
        return [campaign.template_id] if campaign.template_id else []
    ids = list(
        session.execute(
            select(Template.id)
            .where(Template.step == 0, Template.active.is_(True))
            .order_by(Template.variant, Template.id)
        ).scalars()
    )
    return ids or ([campaign.template_id] if campaign.template_id else [])


def queue_preview(session: Session, campaign_id: int, limit: int = 200) -> list[dict[str, object]]:
    """The queue as the review screen shows it, in send order."""
    rows = session.execute(
        select(QueueEntry, Recipient)
        .join(Recipient, QueueEntry.recipient_id == Recipient.id)
        .where(QueueEntry.campaign_id == campaign_id)
        .order_by(QueueEntry.position)
        .limit(limit)
    ).all()
    return [
        {
            "position": entry.position,
            "email": recipient.email,
            "domain": recipient.domain,
            "quality": recipient.quality,
            "state": entry.state,
            "note": entry.note,
        }
        for entry, recipient in rows
    ]


def mark_queued(session: Session, campaign_id: int) -> int:
    """Flag every queued recipient so they cannot be picked by another campaign
    while this one is waiting to run."""
    recipient_ids = list(
        session.execute(
            select(QueueEntry.recipient_id).where(
                QueueEntry.campaign_id == campaign_id,
                QueueEntry.state == QueueState.PENDING.value,
            )
        ).scalars()
    )
    if not recipient_ids:
        return 0
    recipients = session.execute(
        select(Recipient).where(
            Recipient.id.in_(recipient_ids), Recipient.status == RecipientStatus.NEW.value
        )
    ).scalars()
    count = 0
    for recipient in recipients:
        recipient.status = RecipientStatus.QUEUED.value
        count += 1
    return count


def release_queued(session: Session, campaign_id: int) -> int:
    """Undo :func:`mark_queued` when a campaign is stopped, so the addresses
    become available to a future campaign instead of being stranded."""
    # Every entry, not just pending ones: a campaign that ran to completion
    # leaves skipped and failed entries behind, and their recipients are exactly
    # the ones that would otherwise stay `queued` for ever.
    recipient_ids = list(
        session.execute(
            select(QueueEntry.recipient_id).where(QueueEntry.campaign_id == campaign_id)
        ).scalars()
    )
    if not recipient_ids:
        return 0
    recipients = session.execute(
        select(Recipient).where(
            Recipient.id.in_(recipient_ids), Recipient.status == RecipientStatus.QUEUED.value
        )
    ).scalars()
    count = 0
    for recipient in recipients:
        recipient.status = RecipientStatus.NEW.value
        count += 1
    session.flush()
    return count
