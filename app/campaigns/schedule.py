"""Schedule validation and the plan preview.

The point of this module is that you find out a schedule is impossible *before*
approving it, not by watching a campaign quietly under-deliver for a week.
Asking for 200 a day at 90 seconds apart inside an 8-hour window needs 5 hours of
pure sending plus batch pauses; the arithmetic is done here and reported back.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.settings import (
    HARD_DAILY_CEILING,
    MIN_DELAY_SECONDS,
    WEEKDAY_NAMES,
    parse_time,
    parse_weekdays,
)

#: Above this, a personal Gmail starts to look like a bulk sender.
WARN_DAILY_QUOTA = 150

#: Warm-up ladder for a fresh account, applied to the first days of sending.
WARMUP_LADDER = (10, 20, 40, 80)

MIN_WINDOW_MINUTES = 60
MAX_BATCH_SIZE = 25
MIN_BATCH_PAUSE_MINUTES = 2


class ScheduleError(ValueError):
    """A schedule that cannot be run as asked."""


@dataclass(slots=True)
class ScheduleRequest:
    daily_quota: int
    window_start: str = "09:00"
    window_end: str = "17:00"
    weekdays: str = "mon,tue,wed,thu,fri"
    delay_seconds: int = 90
    jitter: float = 0.3
    batch_size: int = 5
    batch_pause_minutes: int = 15
    per_domain_cap: int = 2
    start_date: date | None = None
    timezone: str = "Africa/Tunis"


@dataclass(slots=True)
class SchedulePlan:
    """What the schedule actually means, in plain language and in numbers."""

    daily_quota: int
    effective_first_day: int
    days_needed: int
    first_send: datetime
    last_send: datetime
    window_minutes: int
    minutes_needed: int
    warnings: list[str] = field(default_factory=list)
    #: Advice with an action attached, kept apart from ``warnings`` on purpose.
    #: A warning means "this may hurt you" and is rendered as such; a suggestion
    #: is an offer, and rendering one in amber is what made the old weekend
    #: message read as a complaint about a choice you had already made.
    #: Each entry is ``{"text": str, "weekdays": str}`` - the second being the
    #: value the UI writes into the weekday field if you accept.
    suggestions: list[dict[str, str]] = field(default_factory=list)
    per_day: list[dict[str, object]] = field(default_factory=list)

    def summary(self, total: int) -> str:
        return (
            f"{total} recipients · {self.daily_quota}/day · "
            f"{self.first_send:%a %d %b %H:%M} → about {self.last_send:%a %d %b}"
        )


def validate(request: ScheduleRequest, daily_cap: int) -> ScheduleRequest:
    """Reject anything unrunnable or unsafe.  Raises :class:`ScheduleError`."""
    start = parse_time(request.window_start)
    end = parse_time(request.window_end)
    weekdays = parse_weekdays(request.weekdays)

    if request.daily_quota < 1:
        raise ScheduleError("daily quota must be at least 1")
    if request.daily_quota > HARD_DAILY_CEILING:
        raise ScheduleError(
            f"daily quota {request.daily_quota} exceeds the hard ceiling of "
            f"{HARD_DAILY_CEILING}. Gmail suspends personal accounts near their ~500/day limit."
        )
    if request.daily_quota > daily_cap:
        raise ScheduleError(
            f"daily quota {request.daily_quota} exceeds DAILY_CAP ({daily_cap}). "
            "Raise the cap in .env if you really mean it."
        )
    if request.delay_seconds < MIN_DELAY_SECONDS:
        raise ScheduleError(f"delay must be at least {MIN_DELAY_SECONDS}s between messages")
    if not 1 <= request.batch_size <= MAX_BATCH_SIZE:
        raise ScheduleError(f"batch size must be between 1 and {MAX_BATCH_SIZE}")
    if request.batch_pause_minutes < MIN_BATCH_PAUSE_MINUTES:
        raise ScheduleError(f"batch pause must be at least {MIN_BATCH_PAUSE_MINUTES} minutes")
    if not 1 <= request.per_domain_cap <= 5:
        raise ScheduleError("per-domain cap must be between 1 and 5")
    if not weekdays:
        raise ScheduleError("at least one weekday must be selected")

    window_minutes = _window_minutes(start, end)
    if window_minutes < MIN_WINDOW_MINUTES:
        raise ScheduleError(
            f"send window {request.window_start}-{request.window_end} is "
            f"{window_minutes} minutes; at least {MIN_WINDOW_MINUTES} is required"
        )

    needed = minutes_needed(request)
    if needed > window_minutes:
        raise ScheduleError(
            f"{request.daily_quota} emails at {request.delay_seconds}s apart in batches of "
            f"{request.batch_size} with {request.batch_pause_minutes} min between batches needs "
            f"{needed} minutes, but the window {request.window_start}-{request.window_end} is only "
            f"{window_minutes} minutes. Lower the quota, shorten the delay, or widen the window."
        )

    if request.start_date is not None and request.start_date < date.today():
        raise ScheduleError("start date is in the past")

    return request


def minutes_needed(request: ScheduleRequest) -> int:
    """Wall-clock minutes one full day's quota takes, batch pauses included."""
    quota = request.daily_quota
    batches = max(1, -(-quota // request.batch_size))  # ceiling division
    sending = quota * request.delay_seconds
    pausing = (batches - 1) * request.batch_pause_minutes * 60
    return int((sending + pausing) / 60)


def _window_minutes(start: time, end: time) -> int:
    minutes = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
    return minutes if minutes > 0 else minutes + 24 * 60


def warmup_quota(day_index: int, quota: int, enabled: bool = True) -> int:
    """Quota for the ``day_index``-th day of sending, counting from zero.

    A cold personal Gmail that suddenly sends 200 messages is the single most
    likely way to lose the account, so early days are capped low regardless of
    what the campaign asked for.
    """
    if not enabled:
        return quota
    if day_index < len(WARMUP_LADDER):
        return min(quota, WARMUP_LADDER[day_index])
    return quota


def plan_schedule(
    request: ScheduleRequest,
    total_recipients: int,
    daily_cap: int,
    *,
    warmup_enabled: bool = True,
    days_already_sending: int = 0,
    now: datetime | None = None,
    _with_suggestions: bool = True,
) -> SchedulePlan:
    """Validate, then say what will actually happen day by day.

    ``_with_suggestions`` is private and exists for one reason: the weekend
    suggestion is computed by planning the same campaign the other way and
    comparing, and the alternative plan must not go looking for a suggestion of
    its own.
    """
    validate(request, daily_cap)

    tz = ZoneInfo(request.timezone)
    now = now or datetime.now(tz)
    start = parse_time(request.window_start)
    end = parse_time(request.window_end)
    weekdays = parse_weekdays(request.weekdays)

    warnings: list[str] = []
    if request.daily_quota > WARN_DAILY_QUOTA:
        warnings.append(
            f"{request.daily_quota}/day is high for a personal Gmail; "
            f"under {WARN_DAILY_QUOTA} is much safer."
        )
    if request.delay_seconds < 60:
        warnings.append("Delays under a minute make the pattern look automated.")

    cursor = _first_send_moment(request.start_date, start, end, weekdays, now, tz)
    remaining = total_recipients
    per_day: list[dict[str, object]] = []
    day_index = days_already_sending
    last = cursor

    while remaining > 0 and len(per_day) < 365:
        quota = warmup_quota(day_index, request.daily_quota, warmup_enabled)
        take = min(remaining, quota)
        per_day.append(
            {
                "date": cursor.date().isoformat(),
                "weekday": WEEKDAY_NAMES[cursor.weekday()],
                "count": take,
                "warmup_capped": take < min(remaining + take, request.daily_quota),
            }
        )
        remaining -= take
        last = cursor
        day_index += 1
        cursor = _next_send_day(cursor, weekdays)

    if warmup_enabled and days_already_sending < len(WARMUP_LADDER):
        warnings.append(
            f"Warm-up is on: the first days are capped at {', '.join(map(str, WARMUP_LADDER))} "
            "before the full quota applies."
        )

    return SchedulePlan(
        daily_quota=request.daily_quota,
        effective_first_day=per_day[0]["count"] if per_day else 0,  # type: ignore[arg-type]
        days_needed=len(per_day),
        first_send=_first_send_moment(request.start_date, start, end, weekdays, now, tz),
        last_send=last,
        window_minutes=_window_minutes(start, end),
        minutes_needed=minutes_needed(request),
        warnings=warnings,
        suggestions=_weekend_suggestion(
            request,
            total_recipients,
            daily_cap,
            warmup_enabled=warmup_enabled,
            days_already_sending=days_already_sending,
            now=now,
            last_send=last,
        )
        if _with_suggestions
        else [],
        per_day=per_day,
    )


#: Which of Saturday and Sunday a schedule is leaving on the table.
_WEEKEND_LABELS = {5: "Saturday", 6: "Sunday"}


def _weekend_suggestion(
    request: ScheduleRequest,
    total_recipients: int,
    daily_cap: int,
    *,
    warmup_enabled: bool,
    days_already_sending: int,
    now: datetime,
    last_send: datetime,
) -> list[dict[str, str]]:
    """Offer the weekend when it is off and would genuinely finish sooner.

    The saving is *measured* - the same campaign is planned both ways and the
    finish dates subtracted - rather than asserted, so the date in the sentence
    is the date you get if you accept it.

    Measured in **calendar** days, not sending days. Adding the weekend does not
    change how many sending days a campaign needs - the same total at the same
    quota is the same number of days' work - it changes how much calendar those
    days are spread across. A first attempt at this compared ``days_needed`` and
    was therefore always zero.

    This replaced a warning that fired whenever weekends were selected. That
    warning could only ever appear after the choice was made, and once weekends
    became the configured default it could never be cleared, which is how a
    warning list stops being read at all. The tradeoff it carried is not lost:
    it is stated here, attached to the offer, where it can still change a mind.
    """
    weekdays = parse_weekdays(request.weekdays)
    missing = [day for day in (5, 6) if day not in weekdays]
    if not missing:
        return []

    with_weekend = ",".join(
        name for i, name in enumerate(WEEKDAY_NAMES) if i in weekdays or i in (5, 6)
    )
    # Adding days can never make a schedule invalid - `validate` only requires
    # that at least one weekday is selected - so this cannot raise.
    alternative = plan_schedule(
        replace(request, weekdays=with_weekend),
        total_recipients,
        daily_cap,
        warmup_enabled=warmup_enabled,
        days_already_sending=days_already_sending,
        now=now,
        _with_suggestions=False,
    )

    saved = (last_send.date() - alternative.last_send.date()).days
    if saved < 1:
        # A campaign short enough to finish either way. An offer that changes
        # nothing is the same noise as the warning this replaced.
        return []

    label = " and ".join(_WEEKEND_LABELS[day] for day in missing)
    return [
        {
            "text": (
                f"Add {label} — finishes {saved} day{'s' if saved != 1 else ''} sooner "
                f"({last_send:%a %d %b} → {alternative.last_send:%a %d %b}). "
                "Response rates on weekend sends to company addresses tend to be lower."
            ),
            "weekdays": with_weekend,
        }
    ]


def _first_send_moment(
    start_date: date | None,
    window_start: time,
    window_end: time,
    weekdays: tuple[int, ...],
    now: datetime,
    tz: ZoneInfo,
) -> datetime:
    day = start_date or now.date()
    candidate = datetime.combine(day, window_start, tzinfo=tz)

    # If today's window is already over, or we are mid-window but starting now,
    # keep the real moment rather than pretending we start at 09:00.
    #
    # This used to be skipped whenever ``start_date`` was given, including when
    # it was given as *today* - which is the obvious thing to type when you mean
    # "start now". At 18:04 with a window of 09:10-15:00 the plan then claimed a
    # first send at 09:10 that morning, nine hours in the past, and every day in
    # the projection was one day early.
    if now.date() == day:
        if window_start <= now.time() < window_end:
            candidate = now
        elif now.time() >= window_end:
            candidate = datetime.combine(day + timedelta(days=1), window_start, tzinfo=tz)

    while candidate.weekday() not in weekdays:
        candidate = datetime.combine(
            candidate.date() + timedelta(days=1), window_start, tzinfo=tz
        )
    return candidate


def _next_send_day(current: datetime, weekdays: tuple[int, ...]) -> datetime:
    nxt = current + timedelta(days=1)
    while nxt.weekday() not in weekdays:
        nxt += timedelta(days=1)
    return nxt
