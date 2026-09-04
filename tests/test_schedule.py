"""Schedule feasibility and the warm-up ladder.

These are the rules that stop a schedule from being accepted and then quietly
under-delivering for a week, so they are worth pinning precisely.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import ClassVar
from zoneinfo import ZoneInfo

import pytest

from app.campaigns.schedule import (
    ScheduleError,
    ScheduleRequest,
    minutes_needed,
    plan_schedule,
    validate,
    warmup_quota,
)
from app.settings import HARD_DAILY_CEILING

CAP = 200


def request(**overrides: object) -> ScheduleRequest:
    base = {
        "daily_quota": 50,
        "window_start": "09:00",
        "window_end": "17:00",
        "weekdays": "mon,tue,wed,thu,fri",
        "delay_seconds": 90,
        "batch_size": 5,
        "batch_pause_minutes": 15,
        "per_domain_cap": 2,
        "timezone": "Africa/Tunis",
    }
    base.update(overrides)
    return ScheduleRequest(**base)  # type: ignore[arg-type]


class TestValidate:
    def test_accepts_a_workable_schedule(self) -> None:
        assert validate(request(), CAP)

    def test_rejects_a_schedule_that_cannot_fit_the_window(self) -> None:
        # 200 at 90s plus batch pauses is ~15 hours; the window is 2.
        with pytest.raises(ScheduleError, match=r"needs .* minutes"):
            validate(request(daily_quota=200, window_end="11:00"), 400)

    def test_rejects_quota_above_the_hard_ceiling(self) -> None:
        with pytest.raises(ScheduleError, match="hard ceiling"):
            validate(request(daily_quota=HARD_DAILY_CEILING + 1), 500)

    def test_rejects_quota_above_the_configured_cap(self) -> None:
        with pytest.raises(ScheduleError, match="DAILY_CAP"):
            validate(request(daily_quota=150), 100)

    def test_rejects_a_delay_below_the_floor(self) -> None:
        with pytest.raises(ScheduleError, match="at least 30s"):
            validate(request(delay_seconds=5), CAP)

    def test_rejects_a_window_shorter_than_an_hour(self) -> None:
        with pytest.raises(ScheduleError, match="at least 60"):
            validate(request(daily_quota=1, window_start="09:00", window_end="09:30"), CAP)

    def test_rejects_a_start_date_in_the_past(self) -> None:
        with pytest.raises(ScheduleError, match="in the past"):
            validate(request(start_date=date(2020, 1, 1)), CAP)

    def test_rejects_an_empty_weekday_set(self) -> None:
        with pytest.raises(ValueError, match="at least one weekday"):
            validate(request(weekdays=""), CAP)


class TestMinutesNeeded:
    def test_includes_batch_pauses(self) -> None:
        # 50 emails at 90s = 75 min of sending, plus 9 pauses of 15 min = 135.
        assert minutes_needed(request()) == 75 + 135

    def test_single_batch_has_no_pause(self) -> None:
        assert minutes_needed(request(daily_quota=5, batch_size=5)) == 7


class TestWarmup:
    @pytest.mark.parametrize(
        ("day", "expected"), [(0, 10), (1, 20), (2, 40), (3, 80), (4, 200), (10, 200)]
    )
    def test_ladder(self, day: int, expected: int) -> None:
        assert warmup_quota(day, 200) == expected

    def test_never_raises_the_quota(self) -> None:
        assert warmup_quota(0, 5) == 5

    def test_can_be_disabled(self) -> None:
        assert warmup_quota(0, 200, enabled=False) == 200


class TestPlan:
    def test_reports_days_and_a_finish_date(self) -> None:
        now = datetime(2026, 9, 2, 8, 0, tzinfo=ZoneInfo("Africa/Tunis"))  # a Wednesday
        plan = plan_schedule(request(), 200, CAP, now=now)
        assert plan.days_needed >= 4  # warm-up caps the first days at 10/20/40/80
        assert plan.per_day[0]["count"] == 10
        assert plan.per_day[1]["count"] == 20
        assert any("Warm-up" in w for w in plan.warnings)

    def test_skips_weekends(self) -> None:
        now = datetime(2026, 9, 4, 8, 0, tzinfo=ZoneInfo("Africa/Tunis"))  # a Friday
        plan = plan_schedule(request(), 100, CAP, warmup_enabled=False, now=now)
        weekdays = [entry["weekday"] for entry in plan.per_day]
        assert "sat" not in weekdays
        assert "sun" not in weekdays

    def test_warns_about_a_high_quota(self) -> None:
        # Feasible (180 x 30s plus pauses fits an 8-hour window) but still more
        # volume than a personal Gmail should be pushing.
        plan = plan_schedule(
            request(daily_quota=180, delay_seconds=30, batch_size=20, batch_pause_minutes=2),
            200,
            400,
        )
        assert any("high for a personal Gmail" in w for w in plan.warnings)

    def test_warns_about_a_delay_under_a_minute(self) -> None:
        plan = plan_schedule(request(daily_quota=20, delay_seconds=45), 20, 200)
        assert any("look automated" in w for w in plan.warnings)


class TestStartingToday:
    """"Start date = today" is the obvious thing to type when you mean "start
    now", and it used to produce a plan whose first send was in the past.

    The "today's window has already closed" check was skipped whenever a start
    date was given at all, so at 18:04 with a 09:10-15:00 window the plan
    claimed a first send at 09:10 that morning and every projected day was one
    day early.
    """

    REQUEST: ClassVar[dict[str, object]] = {
        "daily_quota": 50,
        "window_start": "09:10",
        "window_end": "15:00",
        "weekdays": "mon,tue,wed,thu,fri",
        "delay_seconds": 90,
        "batch_size": 5,
        "batch_pause_minutes": 15,
    }

    #: Derived from the real clock, never a literal.
    #:
    #: These first pinned `date(2026, 9, 3)`, which passed on the day they were
    #: written and failed the next morning: `validate` refuses a start date in
    #: the past, and it reads the real `date.today()` rather than the `now` the
    #: test injects. A test that expires overnight is worse than no test.
    @staticmethod
    def _at(hour: int, minute: int = 0) -> datetime:
        """A clock time today, in the schedule's own timezone."""
        return datetime.combine(
            date.today(), time(hour, minute), tzinfo=ZoneInfo("Africa/Tunis")
        )

    def _plan(self, now: datetime, start_date: date | None, *, every_day: bool = False):  # type: ignore[no-untyped-def]
        """``every_day`` for the assertions that are about the *window* rather
        than the weekday, so they do not fail when the suite runs on a Saturday
        and the mon-fri list pushes the answer to Monday."""
        request = dict(self.REQUEST)
        if every_day:
            request["weekdays"] = "mon,tue,wed,thu,fri,sat,sun"
        return plan_schedule(
            ScheduleRequest(**request, start_date=start_date, timezone="Africa/Tunis"),
            34,
            400,
            now=now,
        )

    def test_after_the_window_closes_the_first_send_is_tomorrow(self) -> None:
        # 18:04, window shut at 15:00.
        now = self._at(18, 4)
        plan = self._plan(now, date.today())
        assert plan.first_send.date() > date.today()
        assert plan.first_send > now, "the plan promises a send in the past"

    def test_naming_today_matches_leaving_it_blank(self) -> None:
        """The two mean the same thing and disagreed by a day."""
        now = self._at(18, 4)
        assert self._plan(now, date.today()).first_send == self._plan(now, None).first_send

    def test_mid_window_it_starts_now_not_at_the_window_start(self) -> None:
        now = self._at(11)
        assert self._plan(now, date.today(), every_day=True).first_send == now

    def test_before_the_window_it_waits_for_the_window(self) -> None:
        now = self._at(7)
        plan = self._plan(now, date.today(), every_day=True)
        assert plan.first_send == self._at(9, 10)

    def test_a_future_start_date_is_left_alone(self) -> None:
        ahead = date.today() + timedelta(days=6)
        plan = self._plan(self._at(18, 4), ahead)
        assert plan.first_send.date() == ahead


class TestWarmupProgressIsCarried:
    def test_the_plan_starts_from_the_rung_the_account_is_on(self) -> None:
        """The preview restarted the ladder at rung 0 every time, so after a
        week of sending it promised 10 on the first day while the worker - which
        reads the same figure from the real send history - was already clearing
        the full quota."""
        now = datetime(2026, 9, 3, 7, 0, tzinfo=ZoneInfo("Africa/Tunis"))
        request = ScheduleRequest(
            daily_quota=50, window_start="09:00", window_end="17:00", timezone="Africa/Tunis"
        )
        cold = plan_schedule(request, 200, 400, now=now, days_already_sending=0)
        warm = plan_schedule(request, 200, 400, now=now, days_already_sending=4)
        assert cold.per_day[0]["count"] == 10
        assert warm.per_day[0]["count"] == 50
        assert warm.days_needed < cold.days_needed
        assert not any("Warm-up is on" in w for w in warm.warnings)
