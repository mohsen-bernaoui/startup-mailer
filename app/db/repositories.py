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


def _contains(column: Any, needle: str) -> Any:
    """Case-insensitive substring match, taken literally.

    ``%`` and ``_`` are LIKE metacharacters, so an unescaped search box made
    typing ``%`` match every row and ``_`` match any single character. Not an
    injection - the value is still bound - but a search that does not mean what
    it says.
    """
    escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return column.ilike(f"%{escaped}%", escape="\\")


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
        clauses.append(_contains(Recipient.domain, filters.domain.strip().lstrip("@")))
    if filters.local_part:
        clauses.append(_contains(Recipient.local_part, filters.local_part.strip()))
    if filters.search:
        needle = filters.search.strip()
        clauses.append(
            or_(_contains(Recipient.email, needle), _contains(Recipient.raw, needle))
        )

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
            # Written since the first migration and read by nothing until now,
            # so "when was this file last read" had no answer on any screen.
            Source.extracted_at,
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
            Source.extracted_at,
            Recipient.quality,
            Recipient.status,
        )
    ).all()

    summary: dict[str, dict[str, Any]] = {}
    for filename, kind, duplicate_of, extracted_at, quality, status, count in rows:
        entry = summary.setdefault(
            filename,
            {
                "filename": filename,
                "kind": kind,
                "duplicate_of": duplicate_of,
                "extracted_at": extracted_at.isoformat() if extracted_at else None,
                "clean": 0,
                "repaired": 0,
                "suspect": 0,
                "contacted": 0,
                "blocked": 0,
                "available": 0,
                "total": 0,
            },
        )
        if quality is None:
            continue
        entry[quality] = entry.get(quality, 0) + count
        entry["total"] += count
        # Blocked is its own number rather than part of "contacted". Both are
        # unreachable, but one means "they have heard from me" and the other
        # means "I decided never to write to them" - folding them together made
        # a file look busier than it is, and hid the count that answers "did my
        # blacklist actually take effect here?".
        if status == RecipientStatus.BLOCKED.value:
            entry["blocked"] += count
        elif status in UNREACHABLE:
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


def next_send_step(session: Session, recipient_id: int) -> int:
    """The step a new initial send should use for this recipient.

    Normally 0.  After a deliberate re-contact the address already has a step-0
    row, and the uniqueness index would refuse a second one - so the re-contact
    is recorded one step past whatever exists, which is what it actually is: a
    further message, sent on purpose.
    """
    highest = session.execute(
        select(func.max(Send.step)).where(
            Send.recipient_id == recipient_id, Send.status == SendStatus.SENT.value
        )
    ).scalar()
    return 0 if highest is None else int(highest) + 1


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


# --- dashboard -------------------------------------------------------------


def recent_replies(session: Session, limit: int = 8) -> list[dict[str, Any]]:
    """Who replied, and when we last wrote to them.

    The dashboard had no way to show replies because nothing queried them - and
    a reply is the only outcome this whole system exists to produce.
    """
    rows = session.execute(
        select(Recipient.email, Recipient.domain, func.max(Send.sent_at))
        .join(Send, Send.recipient_id == Recipient.id)
        .where(Recipient.status == RecipientStatus.REPLIED.value)
        .group_by(Recipient.email, Recipient.domain)
        .order_by(func.max(Send.sent_at).desc())
        .limit(limit)
    ).all()
    return [
        {"email": email, "domain": domain, "last_sent": sent.isoformat() if sent else None}
        for email, domain, sent in rows
    ]


def followup_counts(session: Session, now: datetime) -> dict[str, int]:
    """Due today, due this week, still scheduled, sent, and cancelled.

    One pass with conditional sums rather than five ``COUNT(*)`` queries over
    the same table. This is on the dashboard, which polls every fifteen seconds,
    so five statements became five thousand a day for one number each.
    """
    end_of_day = datetime.combine(now.date(), datetime.max.time())
    end_of_week = end_of_day + timedelta(days=7)
    pending = and_(Followup.sent_at.is_(None), Followup.cancelled_at.is_(None))

    def total(condition: Any) -> Any:
        return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)

    row = session.execute(
        select(
            total(and_(pending, Followup.due_at <= end_of_day)),
            total(and_(pending, Followup.due_at <= end_of_week)),
            total(pending),
            total(Followup.sent_at.is_not(None)),
            total(Followup.cancelled_at.is_not(None)),
        )
    ).one()

    keys = ("due_today", "due_this_week", "scheduled", "sent", "cancelled")
    return dict(zip(keys, (int(v) for v in row), strict=True))


def daily_activity(session: Session, days: int = 30) -> list[dict[str, Any]]:
    """One row per calendar day: sent, bounced, failed, and replies received.

    Every day in the window is present, including the ones with nothing on them.
    Charting only the days that have rows draws a line whose x-axis silently
    skips weekends and pauses, which makes a stalled week look like a busy one.

    Replies are counted on the day of the *send* they answer, not the day they
    arrived: nothing records when a reply landed, and attributing it to the send
    is what makes the two series comparable at all.
    """
    today = date.today()
    start = today - timedelta(days=days - 1)
    start_dt = datetime.combine(start, datetime.min.time())

    rows = session.execute(
        select(func.date(Send.sent_at), Send.status, func.count(Send.id))
        .where(Send.sent_at >= start_dt)
        .group_by(func.date(Send.sent_at), Send.status)
    ).all()

    replies = session.execute(
        select(func.date(Send.sent_at), func.count(func.distinct(Send.recipient_id)))
        .join(Recipient, Send.recipient_id == Recipient.id)
        .where(Send.sent_at >= start_dt, Recipient.status == RecipientStatus.REPLIED.value)
        .group_by(func.date(Send.sent_at))
    ).all()

    def key(value: Any) -> str:
        # SQLite returns a string from date(); Postgres returns a date object.
        return str(value)[:10]

    tally: dict[str, dict[str, int]] = {}
    for day, status, count in rows:
        tally.setdefault(key(day), {})[str(status)] = int(count)
    reply_by_day = {key(day): int(count) for day, count in replies}

    series = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        stamp = day.isoformat()
        counts = tally.get(stamp, {})
        series.append(
            {
                "day": stamp,
                "weekday": day.weekday(),
                "sent": counts.get(SendStatus.SENT.value, 0),
                "bounced": counts.get(SendStatus.BOUNCED.value, 0),
                "failed": counts.get(SendStatus.FAILED.value, 0),
                "replied": reply_by_day.get(stamp, 0),
            }
        )
    return series


def recipients_by_status(session: Session) -> dict[str, int]:
    """One grouped count of the recipients table.

    Shared, because ``overall_progress`` and ``status_breakdown`` both needed it
    and each ran the identical query - so the dashboard grouped 9,222 rows twice
    on every fifteen-second poll to produce two views of the same numbers.
    """
    return {
        str(status): int(count)
        for status, count in session.execute(
            select(Recipient.status, func.count(Recipient.id)).group_by(Recipient.status)
        ).tuples()
    }


def status_breakdown(
    session: Session, by_status: dict[str, int] | None = None
) -> list[dict[str, Any]]:
    """Every recipient status with a count, largest first - the whole list in one
    picture rather than four separate numbers that do not visibly add up.

    Pass ``by_status`` when the caller already has it; the argument is optional
    so existing callers keep working unchanged.
    """
    counts = by_status if by_status is not None else recipients_by_status(session)
    total = sum(counts.values())
    return [
        {
            "status": status,
            "count": count,
            "share": round(count / total, 4) if total else 0.0,
        }
        for status, count in sorted(counts.items(), key=lambda kv: -kv[1])
    ]


def overall_progress(
    session: Session, by_status: dict[str, int] | None = None
) -> dict[str, int]:
    """How far through the list you are, and what is left.

    ``by_status`` is optional so a caller that also needs
    :func:`status_breakdown` can group the table once and hand the result to
    both, rather than running the same query twice.
    """
    by_status = by_status if by_status is not None else recipients_by_status(session)
    total = sum(by_status.values())
    contacted = sum(by_status.get(s, 0) for s in UNREACHABLE)
    triage = int(
        session.execute(
            select(func.count(Recipient.id)).where(
                Recipient.quality.in_(("suspect", "repaired")),
                Recipient.status.notin_(UNREACHABLE),
                Recipient.triage_note == "",
            )
        ).scalar_one()
    )
    return {
        "total": total,
        "contacted": contacted,
        "sent": by_status.get(RecipientStatus.SENT.value, 0),
        "replied": by_status.get(RecipientStatus.REPLIED.value, 0),
        "bounced": by_status.get(RecipientStatus.BOUNCED.value, 0),
        "blocked": by_status.get(RecipientStatus.BLOCKED.value, 0),
        "remaining": total - contacted,
        "awaiting_triage": triage,
    }


def variant_performance(session: Session, campaign_id: int | None = None) -> list[dict[str, Any]]:
    """Sent and replies per template variant, optionally for one campaign."""
    stmt = (
        select(
            Template.name,
            Template.variant,
            func.count(Send.id),
            func.coalesce(
                func.sum(
                    case((Recipient.status == RecipientStatus.REPLIED.value, 1), else_=0)
                ),
                0,
            ),
        )
        .join(Send, Send.template_id == Template.id)
        .join(Recipient, Send.recipient_id == Recipient.id)
        .where(Send.status == SendStatus.SENT.value)
        .group_by(Template.name, Template.variant)
        .order_by(Template.variant)
    )
    if campaign_id is not None:
        stmt = stmt.where(Send.campaign_id == campaign_id)
    return [
        {
            "template": name,
            "variant": variant,
            "sent": sent,
            "replied": replied,
            "reply_rate": round(replied / sent, 4) if sent else 0.0,
        }
        for name, variant, sent, replied in session.execute(stmt).all()
    ]


def queued_campaigns(session: Session, limit: int = 5) -> list[dict[str, Any]]:
    """What runs after the current one, and when each starts."""
    rows = list(
        session.execute(
            select(Campaign)
            .where(Campaign.state.in_((CampaignState.QUEUED.value, CampaignState.PAUSED.value)))
            .order_by(Campaign.approved_at, Campaign.id)
            .limit(limit)
        ).scalars()
    )
    if not rows:
        return []

    # One grouped query for every campaign's pending count, rather than calling
    # `campaign_progress` inside the comprehension and issuing 1 + N statements
    # on a list the dashboard rebuilds every fifteen seconds.
    pending = dict(
        session.execute(
            select(QueueEntry.campaign_id, func.count(QueueEntry.id))
            .where(
                QueueEntry.campaign_id.in_([c.id for c in rows]),
                QueueEntry.state == QueueState.PENDING.value,
            )
            .group_by(QueueEntry.campaign_id)
        )
        .tuples()
        .all()
    )

    return [
        {
            "id": campaign.id,
            "name": campaign.name,
            "state": campaign.state,
            "pending": pending.get(campaign.id, 0),
            "starts": (
                campaign.schedule.start_date.isoformat()
                if campaign.schedule and campaign.schedule.start_date
                else None
            ),
            "last_error": campaign.last_error,
        }
        for campaign in rows
    ]


def last_event(session: Session, kind: str) -> datetime | None:
    """When something last happened - used for "last inbox scan"."""
    return session.execute(
        select(func.max(Event.ts)).where(Event.kind == kind)
    ).scalar_one_or_none()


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
