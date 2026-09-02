"""Query helpers shared by the API, the CLI and the worker.

Kept out of the route handlers so the web UI and the command line answer
questions identically - the same filter means the same set of addresses whether
you clicked it or typed it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import Select, and_, case, func, or_, select
from sqlalchemy.orm import Session

from app.db.models import (
    Campaign,
    CampaignState,
    DailyCounter,
    Event,
    Followup,
    QueueEntry,
    QueueState,
    Recipient,
    RecipientSource,
    RecipientStatus,
    Send,
    SendStatus,
    Source,
    Template,
)


@dataclass(slots=True)
class RecipientFilter:
    """The filter set behind both the recipients table and a campaign selection.

    Every field is optional and they combine with AND, which is what makes
    "clean addresses from this file whose local part contains rh" expressible in
    one object that can be stored, replayed and shown back to you.
    """

    source: str | None = None
    quality: list[str] = field(default_factory=list)
    status: list[str] = field(default_factory=list)
    domain: str | None = None
    local_part: str | None = None
    search: str | None = None
    exclude_contacted: bool = True

    def to_payload(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "quality": list(self.quality),
            "status": list(self.status),
            "domain": self.domain,
            "local_part": self.local_part,
            "search": self.search,
            "exclude_contacted": self.exclude_contacted,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> RecipientFilter:
        return cls(
            source=payload.get("source"),
            quality=list(payload.get("quality") or []),
            status=list(payload.get("status") or []),
            domain=payload.get("domain"),
            local_part=payload.get("local_part"),
            search=payload.get("search"),
            exclude_contacted=bool(payload.get("exclude_contacted", True)),
        )


#: Statuses that put an address permanently out of reach.  Selecting one of
#: these is not a filter preference, it is a mistake we refuse to make.
UNREACHABLE = (
    RecipientStatus.SENT.value,
    RecipientStatus.BOUNCED.value,
    RecipientStatus.BLOCKED.value,
    RecipientStatus.REPLIED.value,
)


def recipient_query(filters: RecipientFilter) -> Select[tuple[Recipient]]:
    stmt = select(Recipient)
    clauses = []

    if filters.source:
        # Through the join table, not Recipient.source_id: an address belongs to
        # every file it appears in, and half of them appear in several.
        stmt = stmt.join(
            RecipientSource, RecipientSource.recipient_id == Recipient.id
        ).join(Source, RecipientSource.source_id == Source.id)
        clauses.append(Source.filename == filters.source)
    if filters.quality:
        clauses.append(Recipient.quality.in_(filters.quality))
    if filters.status:
        clauses.append(Recipient.status.in_(filters.status))
    elif filters.exclude_contacted:
        clauses.append(Recipient.status.notin_(UNREACHABLE))
    if filters.domain:
        clauses.append(Recipient.domain.ilike(f"%{filters.domain.strip().lstrip('@')}%"))
    if filters.local_part:
        clauses.append(Recipient.local_part.ilike(f"%{filters.local_part.strip()}%"))
    if filters.search:
        needle = f"%{filters.search.strip()}%"
        clauses.append(or_(Recipient.email.ilike(needle), Recipient.raw.ilike(needle)))

    if clauses:
        stmt = stmt.where(and_(*clauses))
    return stmt.order_by(Recipient.email)


def count_recipients(session: Session, filters: RecipientFilter) -> int:
    stmt = recipient_query(filters).order_by(None).with_only_columns(func.count(Recipient.id))
    return int(session.execute(stmt).scalar_one())


def list_recipients(
    session: Session, filters: RecipientFilter, *, limit: int = 100, offset: int = 0
) -> list[Recipient]:
    stmt = recipient_query(filters).limit(limit).offset(offset)
    return list(session.execute(stmt).scalars())


def source_summary(session: Session) -> list[dict[str, Any]]:
    """Per-file counts for the source picker: how many of each quality, and how
    many have already been contacted."""
    rows = session.execute(
        select(
            Source.filename,
            Source.kind,
            Source.duplicate_of,
            Recipient.quality,
            Recipient.status,
            func.count(Recipient.id),
        )
        .join(RecipientSource, RecipientSource.source_id == Source.id, isouter=True)
        .join(Recipient, Recipient.id == RecipientSource.recipient_id, isouter=True)
        .group_by(
            Source.filename,
            Source.kind,
            Source.duplicate_of,
            Recipient.quality,
            Recipient.status,
        )
    ).all()

    summary: dict[str, dict[str, Any]] = {}
    for filename, kind, duplicate_of, quality, status, count in rows:
        entry = summary.setdefault(
            filename,
            {
                "filename": filename,
                "kind": kind,
                "duplicate_of": duplicate_of,
                "clean": 0,
                "repaired": 0,
                "suspect": 0,
                "contacted": 0,
                "available": 0,
                "total": 0,
            },
        )
        if quality is None:
            continue
        entry[quality] = entry.get(quality, 0) + count
        entry["total"] += count
        if status in UNREACHABLE:
            entry["contacted"] += count
        elif quality in ("clean", "repaired"):
            entry["available"] += count
    return sorted(summary.values(), key=lambda e: (-e["available"], e["filename"]))


# --- daily volume ----------------------------------------------------------


def sends_today(session: Session, day: date) -> int:
    counter = session.get(DailyCounter, day)
    return counter.count if counter else 0


def bump_daily_counter(session: Session, day: date, amount: int = 1) -> int:
    counter = session.get(DailyCounter, day)
    if counter is None:
        counter = DailyCounter(day=day, count=0)
        session.add(counter)
    counter.count += amount
    return counter.count


def first_send_day(session: Session) -> date | None:
    """The day sending started."""
    stmt = select(func.min(DailyCounter.day)).where(DailyCounter.count > 0)
    return session.execute(stmt).scalar_one_or_none()


#: A gap this long means the account is cold again and the ramp should re-apply.
WARMUP_RESET_AFTER_DAYS = 14


def sending_days_before(session: Session, day: date) -> int:
    """How many days mail has actually gone out on, before ``day``.

    The warm-up ramp used to count *calendar* days since the first ever send, so
    sending once and pausing a week put the account straight onto the full quota
    - defeating the main protection against getting the account suspended. Days
    on which nothing was sent do not count as warm-up progress, and a long gap
    resets the ramp entirely.
    """
    days = list(
        session.execute(
            select(DailyCounter.day)
            .where(DailyCounter.count > 0, DailyCounter.day < day)
            .order_by(DailyCounter.day)
        ).scalars()
    )
    if not days:
        return 0

    recent = [days[-1]]
    for earlier, later in zip(reversed(days[:-1]), reversed(days[1:]), strict=True):
        if (later - earlier).days > WARMUP_RESET_AFTER_DAYS:
            break
        recent.append(earlier)
    return len(recent)


# --- campaign state --------------------------------------------------------


def running_campaign(session: Session) -> Campaign | None:
    stmt = select(Campaign).where(Campaign.state == CampaignState.RUNNING.value)
    return session.execute(stmt).scalars().first()


def next_queued_campaign(session: Session) -> Campaign | None:
    stmt = (
        select(Campaign)
        .where(Campaign.state == CampaignState.QUEUED.value)
        .order_by(Campaign.approved_at, Campaign.id)
    )
    return session.execute(stmt).scalars().first()


def next_pending_entry(session: Session, campaign_id: int) -> QueueEntry | None:
    stmt = (
        select(QueueEntry)
        .where(
            QueueEntry.campaign_id == campaign_id,
            QueueEntry.state == QueueState.PENDING.value,
        )
        .order_by(QueueEntry.position)
        .limit(1)
    )
    return session.execute(stmt).scalars().first()


def campaign_progress(session: Session, campaign_id: int) -> dict[str, int]:
    rows = (
        session.execute(
            select(QueueEntry.state, func.count(QueueEntry.id))
            .where(QueueEntry.campaign_id == campaign_id)
            .group_by(QueueEntry.state)
        )
        .tuples()
        .all()
    )
    counts: dict[str, int] = dict(rows)
    return {
        "total": sum(counts.values()),
        "pending": counts.get(QueueState.PENDING.value, 0),
        "sent": counts.get(QueueState.SENT.value, 0),
        "failed": counts.get(QueueState.FAILED.value, 0),
        "skipped": counts.get(QueueState.SKIPPED.value, 0),
    }


def domain_sends(session: Session, domain: str) -> int:
    """How many people at this company have ever been mailed.

    Counted across all campaigns, not just the current one: splitting a list into
    two campaigns used to reset the per-company cap and let five people at the
    same company receive near-identical applications.
    """
    stmt = (
        select(func.count(Send.id))
        .join(Recipient, Send.recipient_id == Recipient.id)
        .where(Send.status == SendStatus.SENT.value, Recipient.domain == domain)
    )
    return int(session.execute(stmt).scalar_one())


# --- events ----------------------------------------------------------------


def record_event(
    session: Session,
    kind: str,
    message: str,
    *,
    level: str = "info",
    payload: dict[str, Any] | None = None,
) -> Event:
    event = Event(kind=kind, message=message, level=level, payload=payload or {})
    session.add(event)
    return event


def recent_events(session: Session, limit: int = 50) -> list[Event]:
    stmt = select(Event).order_by(Event.ts.desc(), Event.id.desc()).limit(limit)
    return list(session.execute(stmt).scalars())


# --- statistics ------------------------------------------------------------


def send_stats(session: Session, days: int = 30) -> dict[str, Any]:
    since = datetime.now() - timedelta(days=days)

    by_status: dict[str, int] = dict(
        session.execute(
            select(Send.status, func.count(Send.id))
            .where(Send.sent_at >= since)
            .group_by(Send.status)
        )
        .tuples()
        .all()
    )

    by_day = [
        {"day": str(day), "count": count}
        for day, count in session.execute(
            select(func.date(Send.sent_at), func.count(Send.id))
            .where(Send.sent_at >= since, Send.status == SendStatus.SENT.value)
            .group_by(func.date(Send.sent_at))
            .order_by(func.date(Send.sent_at))
        ).all()
    ]

    by_source = [
        {"source": filename or "unknown", "sent": count}
        for filename, count in session.execute(
            select(Source.filename, func.count(Send.id))
            .join(Recipient, Send.recipient_id == Recipient.id)
            .join(Source, Recipient.source_id == Source.id, isouter=True)
            .where(Send.status == SendStatus.SENT.value)
            .group_by(Source.filename)
            .order_by(func.count(Send.id).desc())
        ).all()
    ]

    # Per-variant reply rate: the only thing that says which pitch actually
    # works, and the reason templates carry a variant at all.
    by_template = [
        {
            "template": name or "unknown",
            "variant": variant or "-",
            "sent": sent,
            "replied": replied_count,
            "reply_rate": round(replied_count / sent, 4) if sent else 0.0,
        }
        for name, variant, sent, replied_count in session.execute(
            select(
                Template.name,
                Template.variant,
                func.count(Send.id),
                func.coalesce(
                    func.sum(
                        case(
                            (Recipient.status == RecipientStatus.REPLIED.value, 1),
                            else_=0,
                        )
                    ),
                    0,
                ),
            )
            .join(Send, Send.template_id == Template.id)
            .join(Recipient, Send.recipient_id == Recipient.id)
            .where(Send.status == SendStatus.SENT.value)
            .group_by(Template.name, Template.variant)
            .order_by(Template.variant)
        ).all()
    ]

    replied = int(
        session.execute(
            select(func.count(Recipient.id)).where(
                Recipient.status == RecipientStatus.REPLIED.value
            )
        ).scalar_one()
    )
    sent_total = int(
        session.execute(
            select(func.count(Send.id)).where(Send.status == SendStatus.SENT.value)
        ).scalar_one()
    )
    bounced = by_status.get(SendStatus.BOUNCED.value, 0)

    return {
        "by_status": by_status,
        "by_day": by_day,
        "by_source": by_source[:20],
        "by_template": by_template,
        "sent_total": sent_total,
        "replied": replied,
        "bounced": bounced,
        "reply_rate": round(replied / sent_total, 4) if sent_total else 0.0,
        "bounce_rate": round(bounced / sent_total, 4) if sent_total else 0.0,
    }


def recent_bounce_rate(session: Session, hours: int = 1) -> tuple[int, int]:
    """``(bounced, sent)`` in the last ``hours``, for the auto-pause check."""
    since = datetime.now() - timedelta(hours=hours)
    rows: dict[str, int] = dict(
        session.execute(
            select(Send.status, func.count(Send.id))
            .where(Send.sent_at >= since)
            .group_by(Send.status)
        )
        .tuples()
        .all()
    )
    return rows.get(SendStatus.BOUNCED.value, 0), rows.get(SendStatus.SENT.value, 0)


def due_followups(session: Session, now: datetime, limit: int = 50) -> list[Followup]:
    stmt = (
        select(Followup)
        .where(
            Followup.due_at <= now,
            Followup.sent_at.is_(None),
            Followup.cancelled_at.is_(None),
        )
        .order_by(Followup.due_at)
        .limit(limit)
    )
    return list(session.execute(stmt).scalars())
