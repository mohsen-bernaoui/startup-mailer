"""Send-policy rules: blocklist, windows, allowances, jitter, auto-pause.

These decide whether a message goes out at all, which makes them the account's
safety margin.  They are pure functions precisely so they can be tested without
a clock, a network or a mailbox.
"""

from __future__ import annotations

import random
from datetime import datetime, time
from pathlib import Path

import pytest

from app.sending.policy import (
    HealthLimits,
    Suppression,
    daily_allowance,
    in_send_window,
    is_blocked_address,
    next_delay_seconds,
    per_domain_allowed,
    seconds_until_window,
    sending_day_index,
    should_auto_pause,
)
from app.settings import HARD_DAILY_CEILING


class TestBlocklist:
    @pytest.mark.parametrize(
        "email",
        [
            "noreply@company.tn",
            "no-reply@company.tn",
            "postmaster@company.tn",
            "abuse@company.tn",
            "mailer-daemon@company.tn",
            "webmaster@company.tn",
        ],
    )
    def test_blocks_role_addresses(self, email: str) -> None:
        assert is_blocked_address(email)

    @pytest.mark.parametrize("email", ["rh@company.tn", "recrutement@company.tn", "ahmed@x.tn"])
    def test_allows_real_addresses(self, email: str) -> None:
        assert not is_blocked_address(email)

    def test_blocks_your_own_address(self) -> None:
        assert is_blocked_address("me@gmail.com", own_address="me@gmail.com") == "own address"

    def test_ignores_plus_addressing_when_matching(self) -> None:
        assert is_blocked_address("noreply+jobs@company.tn")


class TestSuppression:
    def test_blocks_addresses_and_whole_domains(self, tmp_path: Path) -> None:
        path = tmp_path / "suppression.txt"
        path.write_text("# comment\nrh@blocked.tn\n@competitor.com\n", encoding="utf-8")
        suppression = Suppression(path)
        assert suppression.blocks("rh@blocked.tn")
        assert suppression.blocks("anyone@competitor.com")
        assert not suppression.blocks("rh@allowed.tn")

    def test_missing_file_blocks_nothing(self, tmp_path: Path) -> None:
        assert not Suppression(tmp_path / "absent.txt").blocks("rh@x.tn")

    def test_picks_up_edits_without_a_restart(self, tmp_path: Path) -> None:
        path = tmp_path / "suppression.txt"
        path.write_text("", encoding="utf-8")
        suppression = Suppression(path)
        assert not suppression.blocks("rh@x.tn")
        path.write_text("rh@x.tn\n", encoding="utf-8")
        # mtime resolution is coarse enough that a rewrite may share a timestamp
        import os

        os.utime(path, (0, 0))
        assert suppression.blocks("rh@x.tn")


class TestSendWindow:
    def test_open_inside_the_window_on_a_send_day(self) -> None:
        wednesday = datetime(2026, 9, 2, 10, 0)
        assert in_send_window(wednesday, "09:00", "17:00", "mon,tue,wed,thu,fri")

    def test_closed_outside_the_hours(self) -> None:
        verdict = in_send_window(datetime(2026, 9, 2, 18, 0), "09:00", "17:00", "mon,tue,wed")
        assert not verdict
        assert "outside send window" in verdict.reason

    def test_closed_on_a_non_send_day(self) -> None:
        saturday = datetime(2026, 9, 5, 10, 0)
        verdict = in_send_window(saturday, "09:00", "17:00", "mon,tue,wed,thu,fri")
        assert not verdict
        assert "outside send days" in verdict.reason

    def test_wait_is_bounded_so_config_changes_are_noticed(self) -> None:
        wait = seconds_until_window(datetime(2026, 9, 2, 18, 0), "09:00", "mon,tue,wed,thu,fri")
        assert 60 <= wait <= 3600


class TestDailyAllowance:
    def test_allows_while_under_every_ceiling(self) -> None:
        assert daily_allowance(
            campaign_quota=50,
            settings_cap=200,
            sent_today=10,
            sending_day_index=9,
            warmup_enabled=True,
        )

    def test_the_lowest_ceiling_wins(self) -> None:
        verdict = daily_allowance(
            campaign_quota=50,
            settings_cap=20,
            sent_today=20,
            sending_day_index=9,
            warmup_enabled=False,
        )
        assert not verdict
        assert "20/20" in verdict.reason

    def test_warmup_caps_a_new_account(self) -> None:
        verdict = daily_allowance(
            campaign_quota=200,
            settings_cap=200,
            sent_today=10,
            sending_day_index=0,
            warmup_enabled=True,
        )
        assert not verdict, "day one must stop at 10"

    def test_never_exceeds_the_hard_ceiling(self) -> None:
        verdict = daily_allowance(
            campaign_quota=10_000,
            settings_cap=10_000,
            sent_today=HARD_DAILY_CEILING,
            sending_day_index=99,
            warmup_enabled=False,
        )
        assert not verdict


class TestPerDomain:
    def test_caps_addresses_per_company(self) -> None:
        assert per_domain_allowed(1, 2)
        assert not per_domain_allowed(2, 2)


class TestJitter:
    def test_spreads_around_the_base_delay(self) -> None:
        rng = random.Random(1)
        values = [next_delay_seconds(90, 0.3, rng) for _ in range(200)]
        assert len({round(v, 3) for v in values}) > 100, "a metronome is the thing to avoid"
        assert all(62 <= v <= 118 for v in values)

    def test_zero_jitter_is_exact(self) -> None:
        assert next_delay_seconds(90, 0.0) == 90.0


class TestSendingDayIndex:
    def test_counts_days_actually_sent_on(self) -> None:
        assert sending_day_index(3) == 3

    def test_no_history_means_day_zero(self) -> None:
        assert sending_day_index(0) == 0


class TestWarmupCountsSendingDaysNotCalendarDays:
    """The ramp used to be measured in calendar days since the first send, so
    sending once and pausing a week put the account straight on the full quota -
    which is the opposite of what a warm-up is for."""

    def test_a_gap_does_not_advance_the_ramp(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from datetime import date as _date

        from app.db.models import DailyCounter
        from app.db.repositories import sending_days_before

        with app_db.session_scope() as session:
            session.add(DailyCounter(day=_date(2026, 9, 1), count=10))

        with app_db.session_scope() as session:
            # A week later, still only one day of actual sending has happened.
            assert sending_days_before(session, _date(2026, 9, 8)) == 1
            assert sending_day_index(sending_days_before(session, _date(2026, 9, 8))) == 1

    def test_consecutive_days_advance_it(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from datetime import date as _date

        from app.db.models import DailyCounter
        from app.db.repositories import sending_days_before

        with app_db.session_scope() as session:
            for offset in range(4):
                session.add(DailyCounter(day=_date(2026, 9, 1 + offset), count=10))

        with app_db.session_scope() as session:
            assert sending_days_before(session, _date(2026, 9, 5)) == 4

    def test_a_long_gap_resets_the_ramp(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from datetime import date as _date

        from app.db.models import DailyCounter
        from app.db.repositories import sending_days_before

        with app_db.session_scope() as session:
            for offset in range(5):
                session.add(DailyCounter(day=_date(2026, 6, 1 + offset), count=50))
            session.add(DailyCounter(day=_date(2026, 9, 1), count=5))

        with app_db.session_scope() as session:
            # Three months idle: the account is cold again, so start over.
            assert sending_days_before(session, _date(2026, 9, 2)) == 1

    def test_the_gap_to_today_resets_it_too(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The gap this could not see, and the one that matters most.

        The chain above only ever compared past sending days with each other, so
        the silence between the last message and *now* was invisible. Five solid
        days and then six months of nothing returned the same index as five solid
        days and then one night - and the account went straight back to a full
        day's quota while completely cold, which is the exact thing the ladder
        exists to prevent.
        """
        from datetime import date as _date

        from app.db.models import DailyCounter
        from app.db.repositories import sending_days_before

        with app_db.session_scope() as session:
            for offset in range(5):
                session.add(DailyCounter(day=_date(2026, 9, 1 + offset), count=50))

        with app_db.session_scope() as session:
            # Back the next morning: nothing has changed, the ramp continues.
            assert sending_days_before(session, _date(2026, 9, 6)) == 5
            # Back a fortnight later: still inside the tolerance.
            assert sending_days_before(session, _date(2026, 9, 19)) == 5
            # Back after a real absence: cold account, start the ladder again.
            assert sending_days_before(session, _date(2026, 9, 21)) == 0
            assert sending_days_before(session, _date(2027, 3, 1)) == 0
            assert sending_day_index(sending_days_before(session, _date(2027, 3, 1))) == 0

    def test_the_reset_does_not_move_a_live_account(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Pinned in both directions on purpose. A change to the warm-up quietly
        capping a healthy account at ten messages would be a worse bug than the
        one it fixes, and would look like the mailer had simply stopped."""
        from datetime import date as _date
        from datetime import timedelta

        from app.db.models import DailyCounter
        from app.db.repositories import WARMUP_RESET_AFTER_DAYS, sending_days_before

        with app_db.session_scope() as session:
            for offset in range(5):
                session.add(DailyCounter(day=_date(2026, 9, 1 + offset), count=50))

        last = _date(2026, 9, 5)
        with app_db.session_scope() as session:
            for gap in range(1, WARMUP_RESET_AFTER_DAYS + 1):
                assert sending_days_before(session, last + timedelta(days=gap)) == 5, (
                    f"a {gap}-day gap moved the ramp"
                )


class TestAutoPause:
    def test_pauses_after_consecutive_failures(self) -> None:
        assert "consecutive send failures" in should_auto_pause(5, 0, 0).reason

    def test_pauses_on_a_high_bounce_rate(self) -> None:
        assert "bounce rate" in should_auto_pause(0, 5, 15).reason

    def test_ignores_bounce_rate_on_a_tiny_sample(self) -> None:
        # One bounce out of two is 50%, but two attempts prove nothing.
        assert not should_auto_pause(0, 1, 2)

    def test_healthy_run_continues(self) -> None:
        assert not should_auto_pause(1, 1, 101)

    def test_limits_are_configurable(self) -> None:
        limits = HealthLimits(max_consecutive_failures=2)
        assert should_auto_pause(2, 0, 0, limits)


class TestQuietHours:
    def test_window_wrapping_midnight(self) -> None:
        from app.notify.dispatcher import in_quiet_hours

        start, end = time(22, 0), time(8, 0)
        assert in_quiet_hours(time(23, 30), start, end)
        assert in_quiet_hours(time(3, 0), start, end)
        assert not in_quiet_hours(time(12, 0), start, end)

    def test_window_inside_one_day(self) -> None:
        from app.notify.dispatcher import in_quiet_hours

        assert in_quiet_hours(time(13, 0), time(12, 0), time(14, 0))
        assert not in_quiet_hours(time(15, 0), time(12, 0), time(14, 0))
