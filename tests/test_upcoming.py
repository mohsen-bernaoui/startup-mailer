"""What is about to be sent, and when.

The projection has to agree with the worker. A predicted time that disagrees
with the sender is worse than no prediction, so these tests pin the rules the
worker paces itself by: the window, the weekdays, the daily quota, the warm-up
ladder, what has already gone today, the delay, and the batch pause.

The scenario that prompted all of it: nine at night, a 09:00-17:00 window, and
no screen anywhere that said what was queued or when it would move.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.campaigns import upcoming as up
from app.campaigns.upcoming import (
    Pacing,
    advance,
    finish_estimate,
    start_projection,
)
from app.settings import parse_time

TZ = ZoneInfo("Africa/Tunis")

WEEKDAYS = "mon,tue,wed,thu,fri"


def pacing(**over: object) -> Pacing:
    base: dict[str, object] = {
        "window_start": "09:00", "window_end": "17:00", "weekdays": WEEKDAYS,
        "delay_seconds": 90, "batch_size": 5, "batch_pause_minutes": 15,
        "daily_quota": 50,
    }
    base.update(over)
    return Pacing(**base)  # type: ignore[arg-type]


def at(day: str, clock: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=TZ)


def project(now, *, sent_today=0, days=9, warmup=False, cap=200, **over):  # type: ignore[no-untyped-def]
    return start_projection(
        pacing(**over), now=now, sent_today=sent_today, days_already_sending=days,
        warmup_enabled=warmup, daily_cap=cap,
    )


class TestWhenSendingResumes:
    def test_nine_at_night_waits_for_the_morning(self) -> None:
        """The question this whole feature exists to answer."""
        # 2026-09-02 is a Wednesday.
        result = project(at("2026-09-02", "21:00"))
        assert result.cursor == at("2026-09-03", "09:00")

    def test_before_the_window_opens_it_waits_for_today(self) -> None:
        result = project(at("2026-09-02", "07:30"))
        assert result.cursor == at("2026-09-02", "09:00")

    def test_inside_the_window_the_next_one_is_immediate(self) -> None:
        now = at("2026-09-02", "11:15")
        assert project(now).cursor == now

    def test_friday_night_waits_for_monday(self) -> None:
        """Weekends are excluded, so a Friday evening is a three-day wait."""
        result = project(at("2026-09-04", "21:00"))  # Friday
        assert result.cursor == at("2026-09-07", "09:00")  # Monday

    def test_a_future_start_date_wins_over_the_window(self) -> None:
        result = project(at("2026-09-02", "11:00"), start_date=date(2026, 9, 10))
        assert result.cursor == at("2026-09-10", "09:00")

    def test_the_days_allowance_being_used_up_pushes_to_tomorrow(self) -> None:
        """Mid-window but finished for the day is a different reason for the same
        silence, and it has to produce the same answer."""
        result = project(at("2026-09-02", "11:00"), sent_today=50, daily_quota=50)
        assert result.cursor == at("2026-09-03", "09:00")

    def test_a_partly_used_day_keeps_going(self) -> None:
        now = at("2026-09-02", "11:00")
        result = project(now, sent_today=20, daily_quota=50)
        assert result.cursor == now
        assert result.remaining_today == 30


class TestPacing:
    def test_messages_are_spaced_by_the_delay(self) -> None:
        p = project(at("2026-09-02", "09:00"))
        first = p.cursor
        advance(p, pacing(), warmup_enabled=False, daily_cap=200)
        assert p.cursor - first == timedelta(seconds=90)

    def test_the_batch_pause_is_applied_after_a_full_batch(self) -> None:
        """The worker's `_pace` adds the pause after `batch_size` sends, so a
        projection that ignored it would drift by fifteen minutes per batch."""
        p = project(at("2026-09-02", "09:00"))
        start = p.cursor
        for _ in range(5):
            advance(p, pacing(), warmup_enabled=False, daily_cap=200)
        # Five messages at 90s, plus one batch pause of 15 minutes.
        assert p.cursor - start == timedelta(seconds=5 * 90 + 15 * 60)

    def test_running_out_of_window_rolls_to_the_next_day(self) -> None:
        """Two messages fit before 17:00; the third has nowhere to go today, so
        the cursor - which is always where the *next* message lands - moves to
        tomorrow's opening."""
        p = project(at("2026-09-02", "16:58"))
        advance(p, pacing(), warmup_enabled=False, daily_cap=200)  # 16:59:30
        assert p.cursor.date() == date(2026, 9, 2)
        advance(p, pacing(), warmup_enabled=False, daily_cap=200)  # past 17:00
        assert p.cursor == at("2026-09-03", "09:00")

    def test_running_out_of_quota_rolls_to_the_next_day(self) -> None:
        p = project(at("2026-09-02", "09:00"), daily_quota=3, cap=200)
        for _ in range(3):
            advance(p, pacing(daily_quota=3), warmup_enabled=False, daily_cap=200)
        assert p.cursor.date() == date(2026, 9, 3)

    def test_the_weekend_is_skipped_when_rolling_over(self) -> None:
        p = project(at("2026-09-04", "09:00"), daily_quota=2)  # Friday
        for _ in range(2):
            advance(p, pacing(daily_quota=2), warmup_enabled=False, daily_cap=200)
        assert p.cursor.date() == date(2026, 9, 7)  # Monday


class TestWarmupIsHonoured:
    def test_a_cold_account_is_capped_at_the_first_rung(self) -> None:
        """The ladder is 10, 20, 40, 80. Projecting the full quota for a brand
        new account would promise ten times what actually goes out."""
        result = project(at("2026-09-02", "09:00"), days=0, warmup=True, daily_quota=50)
        assert result.remaining_today == 10

    def test_the_ladder_moves_up_a_rung_the_next_day(self) -> None:
        p = project(at("2026-09-02", "09:00"), days=0, warmup=True, daily_quota=50)
        for _ in range(10):
            advance(p, pacing(), warmup_enabled=True, daily_cap=200)
        assert p.cursor.date() == date(2026, 9, 3)
        assert p.remaining_today == 20

    def test_a_warm_account_gets_the_full_quota(self) -> None:
        result = project(at("2026-09-02", "09:00"), days=9, warmup=True, daily_quota=50)
        assert result.remaining_today == 50

    def test_the_global_cap_still_wins(self) -> None:
        result = project(at("2026-09-02", "09:00"), daily_quota=200, cap=25)
        assert result.remaining_today == 25


class TestOvernightWindow:
    """A window that crosses midnight is legal, and the naive comparison gets it
    backwards."""

    def test_inside_an_overnight_window_sends_now(self) -> None:
        now = at("2026-09-02", "23:30")
        result = project(now, window_start="22:00", window_end="04:00")
        assert result.cursor == now

    def test_outside_an_overnight_window_waits(self) -> None:
        result = project(at("2026-09-02", "12:00"), window_start="22:00", window_end="04:00")
        assert result.cursor == at("2026-09-02", "22:00")


class TestEndpoint:
    @pytest.fixture
    def client(self, app_db):  # type: ignore[no-untyped-def]
        from fastapi.testclient import TestClient

        from app.main import create_app

        with TestClient(create_app()) as test_client:
            yield test_client

    def test_it_answers_on_an_empty_install(self, client) -> None:  # type: ignore[no-untyped-def]
        body = client.get("/api/queue/upcoming").json()
        assert body["sending"] is False
        assert body["items"] == []
        assert body["reason"], "an idle queue must still say why"

    def test_it_reports_the_shape_the_panel_needs(self, client) -> None:  # type: ignore[no-untyped-def]
        body = client.get("/api/queue/upcoming").json()
        for key in ("sending", "reason", "resumes_at", "blocking", "campaign",
                    "pending_total", "followups_due", "finishes_at", "now", "items"):
            assert key in body, f"missing {key}"

    def test_skipping_something_that_is_not_queued_is_refused(self, client) -> None:  # type: ignore[no-untyped-def]
        assert client.post("/api/queue/999/skip", json={}).status_code == 404


class TestFinishEstimate:
    """`finishes_at` used to be computed by calling `advance` once per pending
    message - a measured 32.6 ms at 6,000 pending, on the event loop, on every
    dashboard poll. It now counts whole days instead.

    The risk in that swap is that the cheap version quietly disagrees, so these
    tests check it against the walk it replaced rather than against hand-written
    expectations.
    """

    @staticmethod
    def _walk(p, pending, **kw):  # type: ignore[no-untyped-def]
        """The original O(pending) implementation, kept only as an oracle."""
        proj = start_projection(p, now=kw.pop("now"), **kw)
        last = proj.cursor
        for _ in range(pending):
            last = proj.cursor
            advance(proj, p, warmup_enabled=kw["warmup_enabled"], daily_cap=kw["daily_cap"])
        return last

    @pytest.mark.parametrize("pending", [1, 2, 5, 49, 50, 51, 137, 600])
    @pytest.mark.parametrize(
        ("label", "quota", "sent_today", "days", "warm"),
        [
            ("steady state", 50, 0, 9, False),
            ("cold account", 50, 0, 0, True),
            ("partly used day", 50, 30, 9, False),
            ("small quota", 10, 0, 9, False),
        ],
    )
    def test_it_agrees_with_the_walk_it_replaced(
        self, pending: int, label: str, quota: int, sent_today: int, days: int, warm: bool
    ) -> None:
        now = at("2026-09-03", "10:00")
        p = pacing(daily_quota=quota)
        kw = {"sent_today": sent_today, "days_already_sending": days,
              "warmup_enabled": warm, "daily_cap": 200}
        expected = self._walk(p, pending, now=now, **kw)
        actual = finish_estimate(p, pending, now=now, **kw)
        assert actual == expected, f"{label}, n={pending}"

    def test_it_never_reports_a_time_past_the_window(self) -> None:
        """A tail that overruns rolls to the next day in reality; reporting
        21:40 for a 17:00 window would be plainly wrong."""
        now = at("2026-09-03", "16:55")
        end = finish_estimate(pacing(), 40, now=now, sent_today=0,
                              days_already_sending=9, warmup_enabled=False, daily_cap=200)
        assert end.time() <= parse_time("17:00")

    def test_it_is_cheap_at_realistic_depth(self) -> None:
        """The whole point of the change. The walk took ~33 ms here."""
        import time

        now = at("2026-09-03", "10:00")
        started = time.perf_counter()
        finish_estimate(pacing(), 6000, now=now, sent_today=0,
                        days_already_sending=9, warmup_enabled=False, daily_cap=200)
        elapsed_ms = (time.perf_counter() - started) * 1000
        assert elapsed_ms < 5, f"took {elapsed_ms:.1f} ms; the walk it replaced took ~33 ms"


class TestTheBatchPositionIsRespected:
    """`_sent_in_batch` lived only in memory on the Worker, private and never
    exposed, and this projection started from zero every time - so mid-pause it
    predicted the next send ninety seconds out while the worker was fifteen
    minutes from moving. The screen contradicted the thing it described."""

    def test_starting_mid_batch_brings_the_pause_forward(self) -> None:
        pacing = up.Pacing(
            window_start="00:00", window_end="23:59",
            weekdays="mon,tue,wed,thu,fri,sat,sun",
            delay_seconds=90, batch_size=5, batch_pause_minutes=15, daily_quota=50,
        )
        now = datetime(2026, 9, 4, 10, 0, tzinfo=ZoneInfo("Africa/Tunis"))
        common = {
            "now": now, "sent_today": 0, "days_already_sending": 9,
            "warmup_enabled": False, "daily_cap": 200,
        }
        fresh = up.start_projection(pacing, **common)
        mid = up.start_projection(pacing, **common, sent_in_batch=4)

        assert fresh.sent_in_batch == 0
        assert mid.sent_in_batch == 4, "the worker's real position was ignored"

    def test_a_projection_that_ignores_it_underestimates_the_wait(self) -> None:
        """One more send fills the batch, so the message after it waits fifteen
        minutes rather than ninety seconds."""
        pacing = up.Pacing(
            window_start="00:00", window_end="23:59",
            weekdays="mon,tue,wed,thu,fri,sat,sun",
            delay_seconds=90, batch_size=5, batch_pause_minutes=15, daily_quota=50,
        )
        now = datetime(2026, 9, 4, 10, 0, tzinfo=ZoneInfo("Africa/Tunis"))
        common = {
            "now": now, "sent_today": 0, "days_already_sending": 9,
            "warmup_enabled": False, "daily_cap": 200,
        }
        fresh = up.start_projection(pacing, **common)
        mid = up.start_projection(pacing, **common, sent_in_batch=4)

        # Place two messages on each and compare where the clock ends up.
        step = {"warmup_enabled": False, "daily_cap": 200}
        for _ in range(2):
            up.advance(fresh, pacing, **step)
            up.advance(mid, pacing, **step)
        assert mid.cursor > fresh.cursor, (
            "starting mid-batch must reach the pause sooner, not later"
        )
