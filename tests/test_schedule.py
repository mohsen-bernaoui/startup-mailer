"""Schedule feasibility and the warm-up ladder.

These are the rules that stop a schedule from being accepted and then quietly
under-delivering for a week, so they are worth pinning precisely.
"""

from __future__ import annotations

from datetime import date, datetime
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
