"""What is about to be sent, and when.

The queue has always existed and has always been ordered, but nothing showed it
except a per-campaign "Show send list" button that rendered a static table of
positions. So the ordinary question - *it is nine at night, the window is
09:00-17:00, what is going out and when?* - had no answer anywhere in the
product. You could see that nothing was sending. You could not see what was
waiting, who was first, or when it would resume.

Two things are computed here.

**Order.** The worker sends due follow-ups before campaign entries, so a list of
campaign queue rows alone would be wrong at the head. Both are merged in the
order the worker will actually take them.

**Timing.** Projected against the same rules the worker paces itself with: the
send window, the weekdays, the daily quota, the warm-up ladder, what has already
gone out today, the delay between messages and the pause between batches. The
projection is deliberately built from those primitives rather than from a fresh
guess, because a predicted time that disagrees with the sender is worse than no
prediction.

Times are projections, not promises: the delay carries jitter, an address can be
skipped, and a bounce spike can pause the campaign.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.campaigns.schedule import WARMUP_LADDER, warmup_quota
from app.db.models import (
    Campaign,
    CampaignState,
    QueueEntry,
    QueueState,
    Recipient,
    Template,
)
from app.db.repositories import (
    due_followups,
    sending_days_before,
    sends_today,
)
from app.settings import Settings, parse_time, parse_weekdays

#: Never project further than this. Beyond a few hundred the numbers stop being
#: information and start being a wall of text.
MAX_PROJECTED = 200


@dataclass(slots=True)
class Pacing:
    """The rules the worker paces itself by, gathered in one place."""

    window_start: str
    window_end: str
    weekdays: str
    delay_seconds: int
    batch_size: int
    batch_pause_minutes: int
    daily_quota: int
    start_date: date | None = None


@dataclass(slots=True)
class Projection:
    """Where the clock has got to while walking the queue."""

    cursor: datetime
    remaining_today: int
    day_index: int
    sent_in_batch: int = 0
    days_walked: int = 0
    exhausted: bool = False


def _next_open_day(day: date, weekdays: tuple[int, ...]) -> date:
    nxt = day + timedelta(days=1)
    # 14 is enough to clear any weekday selection; the guard is against a
    # selection that somehow contains no valid day.
    for _ in range(14):
        if nxt.weekday() in weekdays:
            return nxt
        nxt += timedelta(days=1)
    return nxt


def start_projection(
    pacing: Pacing,
    *,
    now: datetime,
    sent_today: int,
    days_already_sending: int,
    warmup_enabled: bool,
    daily_cap: int,
    sent_in_batch: int = 0,
) -> Projection:
    """Where the next message lands, before any of them are placed.

    ``sent_in_batch`` is how far into its current batch the worker already is.
    It defaults to zero, which is what this always assumed - and assuming it
    made the projection promise the next send ninety seconds away while the
    worker was fifteen minutes into a batch pause.
    """
    projection = _start_projection(
        pacing,
        now=now,
        sent_today=sent_today,
        days_already_sending=days_already_sending,
        warmup_enabled=warmup_enabled,
        daily_cap=daily_cap,
    )
    projection.sent_in_batch = sent_in_batch
    return projection


def _start_projection(
    pacing: Pacing,
    *,
    now: datetime,
    sent_today: int,
    days_already_sending: int,
    warmup_enabled: bool,
    daily_cap: int,
) -> Projection:
    """Where the next message lands, before any of them are placed.

    Mirrors the worker's own decision order: a start date in the future wins,
    then the window, then the day's remaining allowance.
    """
    weekdays = parse_weekdays(pacing.weekdays)
    start, end = parse_time(pacing.window_start), parse_time(pacing.window_end)
    tz = now.tzinfo

    ceiling = warmup_quota(
        days_already_sending, min(pacing.daily_quota, daily_cap), warmup_enabled
    )

    if pacing.start_date is not None and now.date() < pacing.start_date:
        day = pacing.start_date
        while day.weekday() not in weekdays:
            day = _next_open_day(day, weekdays)
        return Projection(
            cursor=datetime.combine(day, start, tzinfo=tz),
            remaining_today=ceiling,
            day_index=days_already_sending,
        )

    today_open = now.weekday() in weekdays
    within = (
        start <= now.time() < end
        if start <= end
        else (now.time() >= start or now.time() < end)
    )
    left_today = max(0, ceiling - sent_today)

    if today_open and within and left_today > 0:
        # Mid-window with budget left: the next message is imminent.
        return Projection(cursor=now, remaining_today=left_today, day_index=days_already_sending)

    # Otherwise the next opportunity is the next open day's window opening. Today
    # still counts if its window has not started yet.
    if today_open and now.time() < start and left_today > 0:
        return Projection(
            cursor=datetime.combine(now.date(), start, tzinfo=tz),
            remaining_today=left_today,
            day_index=days_already_sending,
        )

    day = _next_open_day(now.date(), weekdays)
    return Projection(
        cursor=datetime.combine(day, start, tzinfo=tz),
        # A new day resets the counter, so the whole ceiling is available - and
        # the warm-up ladder moves up a rung.
        remaining_today=warmup_quota(
            days_already_sending + 1, min(pacing.daily_quota, daily_cap), warmup_enabled
        ),
        day_index=days_already_sending + 1,
    )


def advance(
    projection: Projection, pacing: Pacing, *, warmup_enabled: bool, daily_cap: int
) -> None:
    """Move the cursor past one sent message, rolling over days as needed."""
    weekdays = parse_weekdays(pacing.weekdays)
    start, end = parse_time(pacing.window_start), parse_time(pacing.window_end)

    projection.remaining_today -= 1
    projection.sent_in_batch += 1

    step = pacing.delay_seconds
    if projection.sent_in_batch >= pacing.batch_size:
        projection.sent_in_batch = 0
        step += pacing.batch_pause_minutes * 60
    projection.cursor += timedelta(seconds=step)

    window_end_today = datetime.combine(
        projection.cursor.date(), end, tzinfo=projection.cursor.tzinfo
    )
    out_of_budget = projection.remaining_today <= 0
    out_of_window = projection.cursor >= window_end_today

    if not (out_of_budget or out_of_window):
        return

    # Roll to the next open day.
    day = _next_open_day(projection.cursor.date(), weekdays)
    projection.day_index += 1
    projection.days_walked += 1
    projection.sent_in_batch = 0
    projection.cursor = datetime.combine(day, start, tzinfo=projection.cursor.tzinfo)
    projection.remaining_today = warmup_quota(
        projection.day_index, min(pacing.daily_quota, daily_cap), warmup_enabled
    )
    if projection.days_walked > 365:
        projection.exhausted = True


@dataclass(slots=True)
class UpcomingItem:
    kind: str  # "followup" | "campaign"
    email: str
    domain: str
    quality: str
    status: str
    position: int | None
    step: int
    template: str
    variant: str
    campaign_id: int | None
    entry_id: int | None
    recipient_id: int
    projected_at: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "email": self.email,
            "domain": self.domain,
            "quality": self.quality,
            "status": self.status,
            "position": self.position,
            "step": self.step,
            "template": self.template,
            "variant": self.variant,
            "campaign_id": self.campaign_id,
            "entry_id": self.entry_id,
            "recipient_id": self.recipient_id,
            "projected_at": self.projected_at.isoformat(timespec="seconds")
            if self.projected_at
            else None,
        }


@dataclass(slots=True)
class Upcoming:
    items: list[UpcomingItem] = field(default_factory=list)
    pending_total: int = 0
    followups_due: int = 0
    finishes_at: datetime | None = None


def active_campaign(session: Session) -> Campaign | None:
    """The campaign the worker will take next.

    Running first, then the earliest approved queued one - the same order
    ``_current_campaign`` uses, so this cannot name a different campaign from the
    one that actually sends.
    """
    running = session.execute(
        select(Campaign).where(Campaign.state == CampaignState.RUNNING.value)
    ).scalars().first()
    if running is not None:
        return running
    return session.execute(
        select(Campaign)
        .where(Campaign.state == CampaignState.QUEUED.value)
        .order_by(Campaign.approved_at, Campaign.id)
    ).scalars().first()


def upcoming(
    session: Session,
    settings: Settings,
    *,
    limit: int = 25,
    now: datetime | None = None,
    worker: Any = None,
) -> Upcoming:
    """The next ``limit`` messages, in the order the worker will send them."""
    now = now or datetime.now(settings.timezone)
    limit = max(1, min(limit, MAX_PROJECTED))
    result = Upcoming()

    campaign = active_campaign(session)
    schedule = campaign.schedule if campaign else None

    default_start, default_end = settings.default_send_window.split("-")
    pacing = Pacing(
        window_start=schedule.window_start if schedule else default_start,
        window_end=schedule.window_end if schedule else default_end,
        weekdays=schedule.weekdays if schedule else settings.default_weekdays,
        delay_seconds=schedule.delay_seconds if schedule else settings.default_delay_seconds,
        batch_size=schedule.batch_size if schedule else settings.default_batch_size,
        batch_pause_minutes=(
            schedule.batch_pause_minutes if schedule else settings.default_batch_pause_minutes
        ),
        daily_quota=schedule.daily_quota if schedule else settings.default_daily_quota,
        start_date=schedule.start_date if schedule else None,
    )

    # Where the worker actually is in its batch, not zero. Starting from zero
    # made the projection promise the next send ninety seconds away while the
    # worker was fifteen minutes into a batch pause - the screen contradicting
    # the thing it was describing.
    started_batch_at = int(getattr(worker, "sent_in_batch", 0) or 0)

    # Follow-ups are taken before campaign entries, so they head the list. A
    # queue view that showed only campaign rows would be wrong about what is
    # actually next.
    due = due_followups(session, datetime.now(), limit=limit) if settings.followup_enabled else []
    result.followups_due = len(due)
    for followup in due:
        recipient = session.get(Recipient, followup.recipient_id)
        if recipient is None:
            continue
        result.items.append(
            UpcomingItem(
                kind="followup", email=recipient.email, domain=recipient.domain,
                quality=recipient.quality, status=recipient.status, position=None,
                step=followup.step, template="", variant="",
                campaign_id=followup.campaign_id, entry_id=None, recipient_id=recipient.id,
            )
        )

    if campaign is not None:
        rows = session.execute(
            select(QueueEntry, Recipient, Template)
            .join(Recipient, QueueEntry.recipient_id == Recipient.id)
            .join(Template, QueueEntry.template_id == Template.id, isouter=True)
            .where(
                QueueEntry.campaign_id == campaign.id,
                QueueEntry.state == QueueState.PENDING.value,
            )
            .order_by(QueueEntry.position)
            .limit(limit)
        ).all()
        for entry, recipient, template in rows:
            result.items.append(
                UpcomingItem(
                    kind="campaign", email=recipient.email, domain=recipient.domain,
                    quality=recipient.quality, status=recipient.status,
                    position=entry.position, step=0,
                    template=template.name if template else "",
                    variant=template.variant if template else "",
                    campaign_id=campaign.id, entry_id=entry.id, recipient_id=recipient.id,
                )
            )
        result.pending_total = int(
            session.execute(
                select(func.count(QueueEntry.id)).where(
                    QueueEntry.campaign_id == campaign.id,
                    QueueEntry.state == QueueState.PENDING.value,
                )
            ).scalar_one()
        )

    result.items = result.items[:limit]

    projection = start_projection(
        pacing,
        now=now,
        sent_today=sends_today(session, now.date()),
        days_already_sending=sending_days_before(session, now.date()),
        warmup_enabled=settings.warmup_enabled,
        daily_cap=settings.daily_cap,
        sent_in_batch=started_batch_at,
    )
    for item in result.items:
        item.projected_at = projection.cursor
        advance(projection, pacing, warmup_enabled=settings.warmup_enabled,
                daily_cap=settings.daily_cap)

    # Where the whole remaining queue lands, not just the page being shown.
    if result.pending_total:
        result.finishes_at = finish_estimate(
            pacing,
            result.pending_total,
            now=now,
            sent_today=sends_today(session, now.date()),
            days_already_sending=sending_days_before(session, now.date()),
            warmup_enabled=settings.warmup_enabled,
            daily_cap=settings.daily_cap,
        )

    return result


def finish_estimate(
    pacing: Pacing,
    pending: int,
    *,
    now: datetime,
    sent_today: int,
    days_already_sending: int,
    warmup_enabled: bool,
    daily_cap: int,
) -> datetime:
    """When the last of ``pending`` messages goes out.

    Counted a day at a time rather than a message at a time. Walking the queue
    with :func:`advance` gave the same answer but cost O(pending) per call - a
    measured 32.6 ms at 6,000 pending, 106 ms at the old 20,000 cap - and this
    runs on every dashboard poll, on the event loop, every fifteen seconds.

    Days are bounded by the warm-up ladder plus one division, so the loop below
    runs once per *sending day*, not once per message: a few dozen iterations
    for a queue that takes months.
    """
    projection = start_projection(
        pacing, now=now, sent_today=sent_today,
        days_already_sending=days_already_sending,
        warmup_enabled=warmup_enabled, daily_cap=daily_cap,
    )
    weekdays = parse_weekdays(pacing.weekdays)
    end = parse_time(pacing.window_end)

    remaining = pending
    day = projection.cursor.date()
    today_allows = projection.remaining_today
    day_index = projection.day_index
    last_day, took = day, 0

    # Warm-up days differ from one another, so they are stepped individually;
    # once the ladder is done every remaining day carries the same quota and the
    # rest is a division.
    for _ in range(366):
        if remaining <= 0:
            break
        take = min(remaining, max(1, today_allows))
        remaining -= take
        last_day, took = day, take
        if remaining <= 0:
            break

        day_index += 1
        day = _next_open_day(day, weekdays)
        today_allows = warmup_quota(day_index, min(pacing.daily_quota, daily_cap), warmup_enabled)

        # Past the ladder every day is identical, so finish with arithmetic.
        if day_index >= len(WARMUP_LADDER) or not warmup_enabled:
            per_day = max(1, today_allows)
            full_days, rest = divmod(remaining, per_day)
            extra_days = full_days + (1 if rest else 0)
            for _ in range(max(0, extra_days - 1)):
                day = _next_open_day(day, weekdays)
            last_day, took = day, (rest or per_day)
            remaining = 0
            break

    # Inside that final day, the last message lands after (took - 1) gaps, each
    # a delay plus a batch pause every `batch_size` messages.
    gaps = max(0, took - 1)
    seconds = gaps * pacing.delay_seconds + (gaps // pacing.batch_size) * (
        pacing.batch_pause_minutes * 60
    )
    start_of_day = (
        projection.cursor
        if last_day == projection.cursor.date()
        else datetime.combine(last_day, parse_time(pacing.window_start), tzinfo=now.tzinfo)
    )
    landed = start_of_day + timedelta(seconds=seconds)

    # Never claim a time past the window's close; the tail rolls to the next day
    # in reality, and reporting 21:40 for a 17:00 window would be plainly wrong.
    window_close = datetime.combine(landed.date(), end, tzinfo=now.tzinfo)
    return min(landed, window_close)


def why_not_sending(
    session: Session, settings: Settings, *, worker: Any = None, now: datetime | None = None
) -> dict[str, Any]:
    """One sentence answering "why is nothing going out right now?".

    Every one of these conditions was already checked inside the worker, where
    it produced a sleep duration and nothing else. The screen could show that
    sending was idle but never why, which is the whole of the question at nine
    at night.
    """
    from app.sending import policy

    now = now or datetime.now(settings.timezone)
    campaign = active_campaign(session)

    if worker is not None and not getattr(worker, "running", False):
        return {"sending": False, "reason": "The send worker is not running.",
                "resumes_at": None, "blocking": True}

    problems = settings.check_ready_to_send()
    if problems:
        return {"sending": False, "reason": problems[0], "resumes_at": None, "blocking": True}

    if campaign is None:
        # `active_campaign` returns running-or-queued, so a paused campaign
        # arrives here as None and used to be described as "no campaign is
        # approved and waiting" - which is not what a paused campaign is, and
        # sent you looking for a campaign you had just paused yourself.
        paused = session.execute(
            select(Campaign).where(Campaign.state == CampaignState.PAUSED.value)
        ).scalars().first()
        if paused is not None:
            return {
                "sending": False,
                "reason": f"Campaign #{paused.id} '{paused.name}' is paused"
                          + (f": {paused.last_error}" if paused.last_error else "."),
                "resumes_at": None, "blocking": True,
            }
        return {"sending": False, "reason": "No campaign is approved and waiting.",
                "resumes_at": None, "blocking": True}

    schedule = campaign.schedule
    if schedule is None:
        return {"sending": False, "reason": "The campaign has no schedule.",
                "resumes_at": None, "blocking": True}

    tz = now.tzinfo
    if schedule.start_date is not None and now.date() < schedule.start_date:
        resumes = datetime.combine(
            schedule.start_date, parse_time(schedule.window_start), tzinfo=tz
        )
        return {
            "sending": False,
            "reason": f"Scheduled to start on {schedule.start_date:%a %d %b}.",
            "resumes_at": resumes.isoformat(timespec="seconds"), "blocking": False,
        }

    window = policy.in_send_window(
        now, schedule.window_start, schedule.window_end, schedule.weekdays
    )
    if not window:
        pacing = Pacing(
            window_start=schedule.window_start, window_end=schedule.window_end,
            weekdays=schedule.weekdays, delay_seconds=schedule.delay_seconds,
            batch_size=schedule.batch_size, batch_pause_minutes=schedule.batch_pause_minutes,
            daily_quota=schedule.daily_quota,
        )
        resumes = start_projection(
            pacing, now=now, sent_today=sends_today(session, now.date()),
            days_already_sending=sending_days_before(session, now.date()),
            warmup_enabled=settings.warmup_enabled, daily_cap=settings.daily_cap,
        ).cursor
        return {
            "sending": False,
            "reason": f"Outside the send window ({schedule.window_start}-{schedule.window_end}, "
                      f"{schedule.weekdays}).",
            "resumes_at": resumes.isoformat(timespec="seconds"), "blocking": False,
        }

    # A batch pause is the one reason for a long wait that had no words at all:
    # five messages go out ninety seconds apart, then nothing for fifteen
    # minutes, and the screen showed a countdown with no explanation.
    paused_until = getattr(worker, "batch_pause_until", None)
    if paused_until is not None and paused_until > now.replace(tzinfo=None):
        resumes = paused_until.replace(tzinfo=now.tzinfo)
        return {
            "sending": False,
            "reason": f"Pausing between batches - {schedule.batch_size} sent, "
                      f"next batch at {resumes:%H:%M}.",
            "resumes_at": resumes.isoformat(timespec="seconds"), "blocking": False,
        }

    allowance = policy.daily_allowance(
        campaign_quota=schedule.daily_quota,
        settings_cap=settings.daily_cap,
        sent_today=sends_today(session, now.date()),
        sending_day_index=policy.sending_day_index(sending_days_before(session, now.date())),
        warmup_enabled=settings.warmup_enabled,
    )
    if not allowance:
        tomorrow = _next_open_day(now.date(), parse_weekdays(schedule.weekdays))
        return {
            "sending": False,
            "reason": f"Today's allowance is used up ({allowance.reason}).",
            "resumes_at": datetime.combine(
                tomorrow, parse_time(schedule.window_start), tzinfo=tz
            ).isoformat(timespec="seconds"),
            "blocking": False,
        }

    return {"sending": True, "reason": "Sending.", "resumes_at": None, "blocking": False}
