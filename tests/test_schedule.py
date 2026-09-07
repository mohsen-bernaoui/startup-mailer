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
from app.settings import HARD_DAILY_CEILING, parse_weekdays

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
        """The start date has to be a day the schedule actually sends on.

        This asked for `today + 6` and asserted the plan started there, which is
        true five days in seven: run it on a Monday and the sixth day is a
        Sunday, which the default weekdays exclude, so the plan correctly moved
        to the Monday after and the test read that as a bug. Advancing to the
        next allowed day keeps the thing being tested - that a future date is not
        pulled forward - and drops the accidental dependency on which day it is
        run.
        """
        ahead = date.today() + timedelta(days=6)
        while ahead.weekday() not in parse_weekdays(request().weekdays):
            ahead += timedelta(days=1)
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


class TestWeekends:
    """Saturday and Sunday were never blocked by code - only by the two stored
    weekday lists - so these pin the behaviour that made that easy to miss."""

    TZ: ClassVar = ZoneInfo("Africa/Tunis")
    # A Thursday, so the very next day tests Friday->Saturday rather than a
    # weekend the projection would have to cross anyway.
    NOW: ClassVar = datetime(2026, 9, 3, 7, 0, tzinfo=ZoneInfo("Africa/Tunis"))

    def test_a_seven_day_week_is_accepted_and_sends_on_the_weekend(self) -> None:
        plan = plan_schedule(
            request(weekdays="mon,tue,wed,thu,fri,sat,sun"), 400, CAP,
            now=self.NOW, warmup_enabled=False,
        )
        assert {"sat", "sun"} <= {day["weekday"] for day in plan.per_day}

    def test_a_weekday_only_week_never_sends_on_the_weekend(self) -> None:
        plan = plan_schedule(request(), 400, CAP, now=self.NOW, warmup_enabled=False)
        assert not {"sat", "sun"} & {day["weekday"] for day in plan.per_day}


class TestWeekendSuggestion:
    NOW: ClassVar = datetime(2026, 9, 3, 7, 0, tzinfo=ZoneInfo("Africa/Tunis"))

    def _plan(self, total: int, **overrides: object):  # type: ignore[no-untyped-def]
        return plan_schedule(
            request(**overrides), total, CAP, now=self.NOW, warmup_enabled=False
        )

    def test_it_offers_the_weekend_when_the_weekend_is_off(self) -> None:
        plan = self._plan(400)
        assert len(plan.suggestions) == 1
        assert plan.suggestions[0]["weekdays"] == "mon,tue,wed,thu,fri,sat,sun"

    def test_the_saving_it_promises_is_the_saving_you_get(self) -> None:
        """The saving is measured by planning it both ways, so accepting the
        offer must land on exactly the finish date the sentence quoted."""
        plan = self._plan(400)
        suggestion = plan.suggestions[0]
        accepted = self._plan(400, weekdays=suggestion["weekdays"])
        saved = (plan.last_send.date() - accepted.last_send.date()).days
        assert saved >= 1
        assert f"{saved} day" in suggestion["text"]
        assert f"{accepted.last_send:%a %d %b}" in suggestion["text"]

    def test_the_saving_is_calendar_days_not_sending_days(self) -> None:
        """Adding the weekend does not reduce how many sending days the same
        total at the same quota needs - it spreads them over less calendar. A
        first cut compared `days_needed` and so was always silent."""
        plan = self._plan(400)
        accepted = self._plan(400, weekdays="mon,tue,wed,thu,fri,sat,sun")
        assert accepted.days_needed == plan.days_needed
        assert accepted.last_send.date() < plan.last_send.date()

    def test_it_is_silent_once_the_weekend_is_on(self) -> None:
        assert self._plan(400, weekdays="mon,tue,wed,thu,fri,sat,sun").suggestions == []

    def test_it_is_silent_when_it_would_save_nothing(self) -> None:
        """A campaign that finishes in one day either way. An offer that changes
        nothing is the same noise as the warning this replaced."""
        assert self._plan(10).suggestions == []

    def test_it_names_only_the_day_that_is_actually_missing(self) -> None:
        text = self._plan(400, weekdays="mon,tue,wed,thu,fri,sun").suggestions[0]["text"]
        assert "Add Saturday —" in text

    def test_the_weekend_is_no_longer_warned_about(self) -> None:
        """It used to warn whenever weekends were selected, which could only
        fire after the choice and - once weekends became the default - could
        never be cleared."""
        plan = self._plan(400, weekdays="mon,tue,wed,thu,fri,sat,sun")
        assert not any("eekend" in w for w in plan.warnings)

    def test_the_alternative_plan_does_not_recurse(self) -> None:
        """The offer is computed by planning the campaign the other way; if that
        plan looked for an offer of its own this would not terminate."""
        plan = plan_schedule(
            request(), 5000, CAP, now=self.NOW, warmup_enabled=False, _with_suggestions=False
        )
        assert plan.suggestions == []
