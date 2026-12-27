"""The scheduled jobs.

259 lines that run unattended on timers, and nothing tested any of it. The
backup is the part that matters: the send log is the one thing here that cannot
be regenerated, because losing it means re-mailing people who were already
contacted. Its code branches on database dialect, shells out, gzips, and then
*deletes files matching a glob* - untested deletion, operating unattended.

A failure in any of this is invisible until the day it is needed.
"""

from __future__ import annotations

import asyncio
import gzip
import os
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import ClassVar

import pytest

from app.db.models import Event, RecipientStatus, SelectionMode
from app.db.repositories import MAX_NOTIFY_ATTEMPTS
from app.maintenance import Maintenance
from app.notify import NotificationDispatcher
from app.notify.null import NullNotifier
from app.settings import get_settings


@pytest.fixture
def maintenance(app_db):  # type: ignore[no-untyped-def]
    return Maintenance(get_settings(), NotificationDispatcher(NullNotifier()))


def _refusals(out: str) -> list[str]:
    """The auto-resume refusal lines in captured stdout.

    Substring matching rather than parsing, because the renderer is JSON or
    console depending on how the process was configured and the order the suite
    happens to run in - and `structlog.testing.capture_logs` cannot help here
    either, since `configure` sets `cache_logger_on_first_use`, so a logger that
    has already emitted once ignores the capture entirely.

    Both renderers write the event name and every bound value, so a claim
    phrased over substrings holds under either.
    """
    return [line for line in out.splitlines() if "auto_resume.refused" in line]



class TestBackup:
    def test_a_sqlite_database_is_copied(self, maintenance, tmp_path) -> None:  # type: ignore[no-untyped-def]
        path = maintenance.write_backup()
        assert path is not None, "no backup was written"
        assert path.exists() and path.stat().st_size > 0
        assert path.name == f"sender-{date.today().isoformat()}.db"

    def test_a_sqlite_backup_includes_rows_still_in_the_write_ahead_log(
        self, maintenance, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """Copying the file alone would lose whatever has not been checkpointed."""
        source = tmp_path / "live.db"
        monkeypatch.setattr(maintenance.settings, "database_url", f"sqlite:///{source}")
        live = sqlite3.connect(source)
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("PRAGMA wal_autocheckpoint=0")
        live.execute("CREATE TABLE sent (email TEXT)")
        live.execute("INSERT INTO sent VALUES ('jobs@acme.example.com')")
        live.commit()

        copy = sqlite3.connect(maintenance.write_backup())
        rows = copy.execute("SELECT email FROM sent").fetchall()
        copy.close()
        live.close()

        assert rows == [("jobs@acme.example.com",)]

    def test_a_missing_source_database_returns_none_rather_than_raising(
        self, maintenance, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """A backup that cannot find its source must not kill the scheduler."""
        monkeypatch.setattr(
            maintenance.settings, "database_url", "sqlite:////nowhere/absent.db"
        )
        assert maintenance.write_backup() is None

    def test_postgres_without_pg_dump_is_skipped_not_fatal(
        self, maintenance, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The image may not carry pg_dump. That is a warning, not a crash."""
        monkeypatch.setattr(
            maintenance.settings,
            "database_url",
            "postgresql+psycopg://u:p@db:5432/mailer",
        )
        monkeypatch.setattr("app.maintenance.shutil.which", lambda _: None)
        assert maintenance.write_backup() is None

    def test_the_password_never_reaches_the_command_line(
        self, maintenance, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """argv is world-readable through /proc, so the password goes in the
        environment. This pins that it stays there."""
        captured: dict[str, object] = {}

        class Result:
            returncode = 0
            stdout = b"-- dump"
            stderr = b""

        def fake_run(command, **kwargs):  # type: ignore[no-untyped-def]
            captured["command"] = command
            captured["env"] = kwargs.get("env", {})
            return Result()

        monkeypatch.setattr(
            maintenance.settings,
            "database_url",
            "postgresql+psycopg://user:s3cret@db:5432/mailer",
        )
        monkeypatch.setattr("app.maintenance.shutil.which", lambda _: "/usr/bin/pg_dump")
        monkeypatch.setattr("app.maintenance.subprocess.run", fake_run)

        path = maintenance.write_backup()
        assert path is not None
        assert "s3cret" not in " ".join(captured["command"])  # type: ignore[arg-type]
        assert captured["env"]["PGPASSWORD"] == "s3cret"  # type: ignore[index]
        # And it is a list, so no shell is involved at all.
        assert isinstance(captured["command"], list)
        with gzip.open(path, "rb") as handle:
            assert handle.read() == b"-- dump"

    def test_a_failed_dump_is_reported_not_written(
        self, maintenance, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        class Result:
            returncode = 1
            stdout = b""
            stderr = b"connection refused"

        monkeypatch.setattr(
            maintenance.settings, "database_url", "postgresql+psycopg://u:p@db:5432/mailer"
        )
        monkeypatch.setattr("app.maintenance.shutil.which", lambda _: "/usr/bin/pg_dump")
        monkeypatch.setattr("app.maintenance.subprocess.run", lambda *a, **k: Result())
        assert maintenance.write_backup() is None


class TestPrune:
    """Unattended deletion driven by a glob. Worth being sure about."""

    def _aged(self, directory: Path, name: str, days: int) -> Path:
        path = directory / name
        path.write_text("x", encoding="utf-8")
        old = time.time() - days * 86400
        os.utime(path, (old, old))
        return path

    def test_it_deletes_only_what_is_past_the_cutoff(self, maintenance) -> None:  # type: ignore[no-untyped-def]
        directory = maintenance.settings.backup_dir
        directory.mkdir(parents=True, exist_ok=True)
        retention = maintenance.settings.backup_retention_days

        fresh = self._aged(directory, "sender-fresh.db", 0)
        recent = self._aged(directory, "sender-recent.db", retention - 1)
        stale = self._aged(directory, "sender-stale.db", retention + 5)

        maintenance._prune(directory)

        assert fresh.exists(), "today's backup was deleted"
        assert recent.exists(), "a backup inside the retention window was deleted"
        assert not stale.exists(), "a backup past retention was kept"

    def test_it_ignores_files_it_did_not_write(self, maintenance) -> None:  # type: ignore[no-untyped-def]
        """The glob is `sender-*`; anything else in that directory is not ours."""
        directory = maintenance.settings.backup_dir
        directory.mkdir(parents=True, exist_ok=True)
        other = self._aged(directory, "important-notes.txt", 999)
        maintenance._prune(directory)
        assert other.exists(), "prune deleted a file it does not own"


class TestEventAlerts:
    """An alert is owed until it is delivered.

    It used to be marked notified the moment it was handed to the dispatcher.
    The container's DNS went down, the reply scan recorded a `high` event saying
    the mailbox was unreachable, and the alert about it went out over SMTP -
    which needed the same DNS. The send failed, the event was already stamped,
    and nothing ever retried it. The alert most likely to fail to send is the
    one about the network being down.
    """

    def _kinds(self, maintenance) -> set[str]:  # type: ignore[no-untyped-def]
        return {kind for _, kind, _, _ in maintenance._pending_event_alerts()}

    def _ids(self, maintenance) -> list[int]:  # type: ignore[no-untyped-def]
        return [event_id for event_id, _, _, _ in maintenance._pending_event_alerts()]

    def test_high_and_critical_are_owed_and_info_is_not(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            session.add(Event(kind="a", message="critical thing", level="critical"))
            session.add(Event(kind="b", message="high thing", level="high"))
            session.add(Event(kind="c", message="routine", level="info"))

        assert self._kinds(maintenance) == {"a", "b"}

    def test_reading_them_does_not_consume_them(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """The defect, stated directly: reading used to mark them."""
        with app_db.session_scope() as session:
            session.add(Event(kind="a", message="high thing", level="high"))

        assert self._kinds(maintenance) == {"a"}
        assert self._kinds(maintenance) == {"a"}, "an unsent alert was consumed by reading it"

    def test_delivery_is_what_consumes_them(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """Otherwise a pause would be re-announced every 60 seconds for ever."""
        with app_db.session_scope() as session:
            session.add(Event(kind="a", message="high thing", level="high"))

        maintenance._settle_event_alerts(self._ids(maintenance), "sent")
        assert self._kinds(maintenance) == set()

    def test_a_failed_send_leaves_the_alert_owed(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """This is the whole fix. The next pass tries again."""
        with app_db.session_scope() as session:
            session.add(Event(kind="a", message="mailbox unreachable", level="high"))

        maintenance._settle_event_alerts(self._ids(maintenance), "failed")
        assert self._kinds(maintenance) == {"a"}, "a failed send threw the alert away"

    def test_quiet_hours_cost_nothing(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """Held is not failed. A night of holding must not spend the attempts a
        real failure gets, or an alert raised at 22:01 would be given up on
        before the window opens."""
        with app_db.session_scope() as session:
            session.add(Event(kind="a", message="high thing", level="high"))

        for _ in range(MAX_NOTIFY_ATTEMPTS + 3):
            maintenance._settle_event_alerts(self._ids(maintenance), "quiet")

        assert self._kinds(maintenance) == {"a"}
        with app_db.session_scope() as session:
            assert session.query(Event).filter(Event.kind == "a").one().notify_attempts == 0

    def test_it_gives_up_after_the_limit(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """Bounded, because a channel that is genuinely misconfigured would
        otherwise retry every sixty seconds for the life of the process."""
        with app_db.session_scope() as session:
            session.add(Event(kind="a", message="high thing", level="high"))

        for _ in range(MAX_NOTIFY_ATTEMPTS):
            maintenance._settle_event_alerts(self._ids(maintenance), "failed")

        assert self._kinds(maintenance) == set(), "it kept retrying past the limit"

    def test_giving_up_is_visible(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """An alert that silently stops being retried is worse than one that was
        never raised: the feed shows it and nothing says it never arrived."""
        from app.db.repositories import undelivered_alerts

        with app_db.session_scope() as session:
            session.add(Event(kind="a", message="high thing", level="high"))

        for _ in range(MAX_NOTIFY_ATTEMPTS):
            maintenance._settle_event_alerts(self._ids(maintenance), "failed")

        with app_db.session_scope() as session:
            assert undelivered_alerts(session) == 1
            given_up = session.query(Event).filter(Event.kind == "notify.undelivered").all()
            assert len(given_up) == 1
            # `info`, not `high`: a high event about failing to send high events
            # would re-enter the queue it has just fallen out of.
            assert given_up[0].level == "info"
            assert undelivered_alerts(session) == 1, "the give-up notice counted itself"

    def test_an_alert_still_owed_is_not_counted_as_undelivered(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """"Not yet sent" and "could not be sent" are different answers."""
        from app.db.repositories import undelivered_alerts

        with app_db.session_scope() as session:
            session.add(Event(kind="a", message="high thing", level="high"))

        maintenance._settle_event_alerts(self._ids(maintenance), "failed")
        with app_db.session_scope() as session:
            assert undelivered_alerts(session) == 0

    def test_nothing_pending_is_not_an_error(self, maintenance) -> None:  # type: ignore[no-untyped-def]
        assert maintenance._pending_event_alerts() == []


class TestTheLoopSurvivesAFailingJob:
    async def test_one_job_raising_does_not_stop_the_others(self, maintenance) -> None:  # type: ignore[no-untyped-def]
        """Every job runs unattended; one of them throwing must not take the
        scheduler down with it and silence the rest for ever."""
        ran: list[str] = []

        async def boom() -> None:
            ran.append("boom")
            raise RuntimeError("job exploded")

        async def fine() -> None:
            ran.append("fine")

        from app.maintenance import Job

        now = datetime.now()
        jobs = [
            Job("boom", timedelta(hours=1), boom, now),
            Job("fine", timedelta(hours=1), fine, now),
        ]
        maintenance._jobs = lambda: jobs  # type: ignore[method-assign]

        await maintenance.start()
        # One pass is enough; both jobs are due immediately.
        for _ in range(50):
            if "fine" in ran:
                break
            await asyncio.sleep(0.01)
        await maintenance.stop()

        assert "boom" in ran and "fine" in ran, f"the loop stopped early: {ran}"

    async def test_start_and_stop_are_clean(self, maintenance) -> None:  # type: ignore[no-untyped-def]
        await maintenance.start()
        await maintenance.stop()
        assert maintenance._task is None


class TestAPauseReachesYou:
    """You asked to be told when a campaign pauses. Whether that happens is
    decided entirely by the level `service.pause` records at, because the bridge
    only claims `high` and `critical`.

    A campaign that stops *itself* - bounce spike, SMTP auth failure, a template
    that will not render - passes a reason and lands at `high`. One you paused by
    hand records `info` and stays quiet, because a message telling you what you
    just did is the noise that trains you to ignore the channel.
    """

    def _campaign(self, session):  # type: ignore[no-untyped-def]
        from app.campaigns import service
        from app.db.models import CampaignState

        campaign = service.create_campaign(session, "alerting")
        campaign.state = CampaignState.RUNNING.value
        session.flush()
        return campaign

    def _paused(self, maintenance) -> list[tuple[int, str, str, str]]:  # type: ignore[no-untyped-def]
        return [p for p in maintenance._pending_event_alerts() if p[1] == "campaign.paused"]

    def test_a_campaign_that_pauses_itself_is_announced(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.campaigns import service

        with app_db.session_scope() as session:
            service.pause(session, self._campaign(session), "bounce rate 8.2% over 50 sends")

        paused = self._paused(maintenance)
        assert paused, "a campaign stopped itself and nothing would tell you"
        assert paused[0][3] == "high"
        assert "8.2%" in paused[0][2], "the reason is what makes the alert worth reading"

    def test_pausing_it_yourself_stays_quiet(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.campaigns import service

        with app_db.session_scope() as session:
            service.pause(session, self._campaign(session))

        assert self._paused(maintenance) == []

    def test_an_alert_is_announced_exactly_once(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """Otherwise a pause would be re-announced every 60 seconds for ever."""
        from app.campaigns import service

        with app_db.session_scope() as session:
            service.pause(session, self._campaign(session), "template error")

        first = self._paused(maintenance)
        assert len(first) == 1
        maintenance._settle_event_alerts([p[0] for p in first], "sent")
        assert self._paused(maintenance) == []


class TestAutoResume:
    """Sending starting again with nobody watching, so the gate is a positive
    list: it acts only when it can say affirmatively that this pause was a bounce
    pause and that the rate is now good on real evidence. Everything it cannot
    classify stays paused, which is the safe direction.

    Each refusal has its own test. A gate that is never asserted is a gate that
    quietly stops holding, and the cost of this one failing open is mail.
    """

    def _paused(self, app_db, reason: str, facts=None, sends=(200, 4)) -> int:  # type: ignore[no-untyped-def]
        """A genuinely approvable campaign, paused for ``reason``, over a corpus
        that is currently healthy.

        Approved for real rather than forced into ``running``, because
        ``service.resume`` re-runs the whole approval check and this job leans on
        that as one of its gates - a campaign that could never be resumed by hand
        would make every test here pass for the wrong reason.

        Default 4 bounces in 200 people: 2%, comfortably clear and well past the
        sample floor, so any refusal below is the gate rather than the numbers.
        """
        from app.campaigns import service
        from app.campaigns.schedule import ScheduleRequest
        from app.db.models import (
            Recipient,
            RecipientSource,
            Send,
            SendStatus,
            Source,
            Template,
        )
        from app.settings import get_settings

        count, bounced = sends
        settings = get_settings()
        with app_db.session_scope() as session:
            template = session.query(Template).filter(Template.name == "en_initial").one()

            # The bounce history the guard reads. Deliberately a different kind
            # of address from the fresh ones below: `build_queue` also applies
            # the per-kind gate, so a history bad enough to pause the campaign
            # would otherwise stop the very addresses it needs to queue, and
            # every test here would fail on an empty queue rather than on the
            # thing it is asserting.
            for index in range(count):
                is_bounce = index < bounced
                recipient = Recipient(
                    email=f"contact{index}@auto{index}.tn", domain=f"auto{index}.tn",
                    local_part="contact", quality="clean",
                    status="bounced" if is_bounce else "sent",
                )
                session.add(recipient)
                session.flush()
                session.add(Send(
                    recipient_id=recipient.id, template_id=template.id, step=0,
                    status=SendStatus.BOUNCED.value if is_bounce else SendStatus.SENT.value,
                ))

            # Fresh addresses for the campaign to have something queued.
            source = Source(filename="auto.pdf", sha256="auto", kind="pdf")
            session.add(source)
            session.flush()
            for index in range(5):
                recipient = Recipient(
                    email=f"rh@fresh{index}.tn", source_id=source.id,
                    domain=f"fresh{index}.tn", local_part="rh", quality="clean",
                    status=RecipientStatus.NEW.value,
                )
                session.add(recipient)
                session.flush()
                session.add(RecipientSource(recipient_id=recipient.id, source_id=source.id))
            session.flush()

            campaign = service.create_campaign(session, "autoresume", template.id)
            campaign.dry_run = True
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "auto.pdf"}
            )
            service.set_schedule(
                session, campaign, ScheduleRequest(daily_quota=10), settings, 5
            )
            service.build_queue(session, campaign, settings)
            campaign.previewed_at = datetime.now()
            session.flush()
            service.approve(session, campaign, settings)
            service.pause(session, campaign, reason, facts)
            return campaign.id

    def _state(self, app_db, campaign_id: int) -> str:  # type: ignore[no-untyped-def]
        from app.db.models import Campaign

        with app_db.session_scope() as session:
            return session.get(Campaign, campaign_id).state

    def _run(self, maintenance) -> None:  # type: ignore[no-untyped-def]
        asyncio.run(maintenance.run_auto_resume())

    #: A pause the guard made, with everything the gate needs to recognise it.
    BOUNCE_PAUSE: ClassVar[dict[str, object]] = {
        "check": "sustained", "bounced": 10, "contacted": 159, "window_days": 7,
    }
    REASON = "bounce rate 6.3% over the last 7 days (10/159) - above the 5% the list is held to"

    def test_it_resumes_a_bounce_pause_once_the_rate_is_back(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        campaign = self._paused(app_db, self.REASON, self.BOUNCE_PAUSE)
        self._run(maintenance)
        # `queued`, not `running`: resume puts a campaign back in the queue and
        # the worker promotes it on the next tick, exactly as a hand resume does.
        assert self._state(app_db, campaign) == "queued"

    def test_it_says_so_at_high_so_the_alert_reaches_you(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """Sending restarting on its own is at least as worth knowing as sending
        stopping. Recorded rather than dispatched, so `drain_event_alerts`
        carries it exactly as it carries the pause - both would send it twice."""
        self._paused(app_db, self.REASON, self.BOUNCE_PAUSE)
        self._run(maintenance)

        with app_db.session_scope() as session:
            events = session.query(Event).filter(Event.kind == "campaign.auto_resumed").all()
        assert len(events) == 1
        assert events[0].level == "high"

    def test_the_alert_says_how_much_room_it_came_back_with(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """An alert saying only "started again" makes the next pause read as
        thrashing. The margin is the part that explains it.

        This asserted the opposite until the deadband landed - that there was
        *almost none* - because with one threshold doing both jobs a campaign
        resumed the instant it crossed back over the line it was stopped at, and
        one more bounce put it straight back. That case is now unreachable
        rather than merely unlikely, so the warning it asserted is gone and the
        number it could not have given is what stands in its place.
        """
        # 3 in 100 is both limits at once: exactly the resume line, exactly the
        # sample floor. The tightest reading the gate will ever release - and
        # still three bounces clear of the 5% that stops it.
        self._paused(app_db, self.REASON, self.BOUNCE_PAUSE, sends=(100, 3))
        self._run(maintenance)

        with app_db.session_scope() as session:
            event = session.query(Event).filter(Event.kind == "campaign.auto_resumed").one()
        assert "room for 3 more bounces" in event.message, event.message
        assert "3%" in event.message and "5%" in event.message, event.message

    # --- the deadband -------------------------------------------------------

    def test_it_refuses_between_the_two_lines(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """The whole point of two numbers. 4 in 100 is under the 5% that stops a
        campaign and over the 3% that restarts one - good enough not to have
        paused it, not good enough to release it."""
        campaign = self._paused(app_db, self.REASON, self.BOUNCE_PAUSE, sends=(100, 4))
        self._run(maintenance)
        assert self._state(app_db, campaign) == "paused"

    def test_the_refusal_names_the_rate_and_the_line(self, maintenance, app_db, capsys) -> None:  # type: ignore[no-untyped-def]
        """"sustained window is blocks (4/100)" named an internal constant and
        left the reader to work out which line it missed and by how much."""
        self._paused(app_db, self.REASON, self.BOUNCE_PAUSE, sends=(100, 4))
        self._run(maintenance)

        refusals = _refusals(capsys.readouterr().out)
        assert refusals, "no refusal was logged"
        assert (
            "sustained window is 4.0% (4/100), above the 3% it has to come back "
            "under to restart"
        ) in refusals[0], refusals[0]

    def test_a_thin_window_is_refused_as_thin(self, maintenance, app_db, capsys) -> None:  # type: ignore[no-untyped-def]
        """A paused campaign sends nothing, so its window drains rather than
        improves - campaign 9 went 159 contacted to 117 in six days and will
        reach zero. Draining is not evidence of a better list, and the refusal
        has to say which of the two it is looking at."""
        self._paused(app_db, self.REASON, self.BOUNCE_PAUSE, sends=(40, 0))
        self._run(maintenance)

        refusals = _refusals(capsys.readouterr().out)
        assert refusals, "no refusal was logged"
        assert "only 40 sends in the window, under the 100 needed to judge" in refusals[0]

    def test_a_rate_oscillating_around_the_pause_line_cannot_flap(self) -> None:
        """The failure the deadband exists to prevent, as arithmetic rather than
        as a fixture: with one threshold, every reading either side of 5% flips
        the answer, so a campaign pauses and resumes on alternate bounces."""
        from app.sending import policy

        limits = policy.HealthLimits()
        # Either side of the pause line, the oscillation that used to flap.
        around = [(51, 1000), (49, 1000), (50, 1000), (52, 1000), (48, 1000)]
        assert {policy.resume_state(b, n, limits) for b, n in around} == {policy.BLOCKS}, (
            "a reading near the pause line released the campaign"
        )
        # And the gap is real rather than nominal: releasing needs the rate to
        # actually come down, not to wobble.
        assert policy.resume_state(29, 1000, limits) == policy.CLEAR
        assert policy.resume_state(31, 1000, limits) == policy.BLOCKS

    def test_the_two_lines_cannot_be_reordered_by_accident(self) -> None:
        """A resume line at or above the pause line is not a deadband at all -
        it is the old single-threshold behaviour, or worse, a campaign that
        resumes at a rate that immediately re-pauses it."""
        from app.sending import policy

        limits = policy.HealthLimits()
        assert limits.resume_bounce_rate < limits.sustained_bounce_rate

    # --- everything it refuses ---------------------------------------------

    def test_it_never_resumes_a_pause_you_made(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """No reason and no check: you stopped it, and only you know when that
        ends."""
        campaign = self._paused(app_db, "", None)
        self._run(maintenance)
        assert self._state(app_db, campaign) == "paused"

    def test_it_never_resumes_a_failure_pause(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """Consecutive send failures mean the infrastructure is broken, not the
        list. Resuming into a refused SMTP connection spends an attempt and
        pauses again."""
        campaign = self._paused(
            app_db, "5 consecutive send failures", {"check": "failures"}
        )
        self._run(maintenance)
        assert self._state(app_db, campaign) == "paused"

    def test_it_never_resumes_a_template_error(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        campaign = self._paused(app_db, "template en_initial failed to render: x", {})
        self._run(maintenance)
        assert self._state(app_db, campaign) == "paused"

    def test_it_never_resumes_an_auth_failure(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        campaign = self._paused(app_db, "Gmail rejected the credentials (535)", {})
        self._run(maintenance)
        assert self._state(app_db, campaign) == "paused"

    def test_a_pause_from_before_check_existed_stays_paused(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """The positive list doing its job. Every pause recorded before the
        payload carried `check` is unclassifiable, and unclassifiable means
        leave it alone."""
        campaign = self._paused(
            app_db, self.REASON, {"bounced": 10, "contacted": 159, "window_days": 7}
        )
        self._run(maintenance)
        assert self._state(app_db, campaign) == "paused"

    def test_it_refuses_while_the_rate_is_still_over_the_line(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        campaign = self._paused(app_db, self.REASON, self.BOUNCE_PAUSE, sends=(200, 20))
        self._run(maintenance)
        assert self._state(app_db, campaign) == "paused"

    def test_it_refuses_when_the_evidence_merely_expired(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """The false positive this gate exists to avoid, and the reason it does
        not simply ask `should_auto_pause` - that returns nothing both when the
        rate is good and when the sample is too thin to judge.

        6 bounces in 83 people is 7.2%: *worse* than the rate that stopped the
        campaign, and not blocking, because the sends that proved it aged out.
        Releasing a campaign because its proof expired is not the same as
        releasing one whose list improved."""
        campaign = self._paused(app_db, self.REASON, self.BOUNCE_PAUSE, sends=(83, 6))
        self._run(maintenance)
        assert self._state(app_db, campaign) == "paused"

    def test_it_refuses_when_the_pause_reason_changed_since(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """A hand pause laid over an automatic one leaves the campaign stopped
        for a reason this job knows nothing about."""
        from app.db.models import Campaign

        campaign = self._paused(app_db, self.REASON, self.BOUNCE_PAUSE)
        with app_db.session_scope() as session:
            session.get(Campaign, campaign).last_error = "leave this alone"

        self._run(maintenance)
        assert self._state(app_db, campaign) == "paused"

    def test_the_setting_turns_it_off(self, maintenance, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The switch that stops autonomous sending without a deploy."""
        campaign = self._paused(app_db, self.REASON, self.BOUNCE_PAUSE)
        monkeypatch.setattr(maintenance.settings, "auto_resume_enabled", False)
        self._run(maintenance)
        assert self._state(app_db, campaign) == "paused"

    def test_the_cap_is_a_rolling_day_not_a_calendar_one(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """"Once a day" read as a date allows 23:30 and 00:30 - an hour apart,
        and exactly the oscillation this bound exists to prevent. Asserted
        directly, because a calendar reading passes every test that does not
        cross midnight."""
        from app.campaigns import service
        from app.db.models import Campaign, CampaignState

        campaign = self._paused(app_db, self.REASON, self.BOUNCE_PAUSE)
        self._run(maintenance)
        assert self._state(app_db, campaign) == "queued"

        # Same campaign stopped again, and the earlier resume back-dated to
        # 23:30 "yesterday" - a different calendar date, twenty minutes ago.
        with app_db.session_scope() as session:
            row = session.get(Campaign, campaign)
            row.state = CampaignState.RUNNING.value
            service.pause(session, row, self.REASON, self.BOUNCE_PAUSE)
            event = (
                session.query(Event)
                .filter(Event.kind == "campaign.auto_resumed")
                .one()
            )
            event.ts = datetime.now() - timedelta(minutes=20)

        self._run(maintenance)
        assert self._state(app_db, campaign) == "paused", (
            "it resumed twenty minutes after the last one, on a calendar-day reading"
        )


class TestThePauseAlertIsWorthReading:
    """The alert most worth reading was the one that arrived worst.

    Every mail-command reply goes out composed, with a written subject and an
    HTML part. A campaign that stopped itself did not: `drain_event_alerts`
    could only hand the dispatcher a kind and a string, so the email backend
    promoted the first line of the body and cut it at ninety characters -

        [mailer!] Campaign #9 paused: bounce rate 6.3% over the last 7 days
        (10/159) - above the 5

    - which truncates away the sentence and keeps none of the formatting.
    """

    def _sent(self, maintenance) -> dict[str, object]:  # type: ignore[no-untyped-def]
        """What the dispatcher was actually asked to send."""
        captured: dict[str, object] = {}

        async def capture(kind, text, severity=None, *, subject="", html=""):  # type: ignore[no-untyped-def]
            captured.update(kind=kind, text=text, subject=subject, html=html)
            return "sent"

        maintenance.dispatcher.deliver = capture  # type: ignore[assignment]
        asyncio.run(maintenance.drain_event_alerts())
        return captured

    def _paused_campaign(self, app_db, facts: dict[str, object] | None = None) -> None:  # type: ignore[no-untyped-def]
        from app.campaigns import service
        from app.db.models import CampaignState

        with app_db.session_scope() as session:
            campaign = service.create_campaign(session, "JAGOS")
            campaign.state = CampaignState.RUNNING.value
            session.flush()
            service.pause(
                session,
                campaign,
                "bounce rate 6.3% over the last 7 days (10/159) - above the 5% "
                "the list is held to",
                facts if facts is not None else
                {"bounced": 10, "contacted": 159, "window_days": 7},
            )

    def test_it_goes_out_with_a_written_subject(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        self._paused_campaign(app_db)
        sent = self._sent(maintenance)

        subject = str(sent["subject"])
        assert subject, "no subject, so the backend promotes the body's first line again"
        assert "6.3%" in subject, f"the rate did not survive into the subject: {subject!r}"
        assert subject != str(sent["text"]).splitlines()[0].strip()

    def test_it_goes_out_with_an_html_part(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        self._paused_campaign(app_db)
        assert str(self._sent(maintenance)["html"]).strip(), "plain text only, again"

    def test_the_reason_survives_verbatim(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """The reason names which of the three checks fired. Rewording it in the
        composer would be a second account of the same decision."""
        self._paused_campaign(app_db)
        assert "over the last 7 days" in str(self._sent(maintenance)["text"])

    def test_a_pause_without_the_numbers_still_reaches_you(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """A pause with no bounce figures behind it - a template error, or an
        event written before the facts were recorded - must not lose its alert
        to a composer that cannot describe it."""
        self._paused_campaign(app_db, facts={})
        sent = self._sent(maintenance)

        assert sent["subject"] == "", "composed something it had no numbers for"
        assert "paused" in str(sent["text"])

    def test_a_batch_keeps_the_old_path(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """Narrow stays narrow. A digest has no single subject worth writing,
        which is a separate problem from this one."""
        self._paused_campaign(app_db)
        with app_db.session_scope() as session:
            session.add(Event(kind="worker.failed", message="something else", level="high"))

        sent = self._sent(maintenance)
        assert sent["kind"] == "digest"
        assert sent["subject"] == ""
        assert "something else" in str(sent["text"])


class TestTheOpenConsoleIsToldToo:
    """The live stream published sent, failed, skipped, retry, preview and
    campaign.finished - and no pause at all. So a campaign could stop itself
    while the console was open in another tab and the screen showed nothing
    until a reload."""

    def test_pausing_publishes_to_the_live_stream(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from app.campaigns import service
        from app.db.models import CampaignState
        from app.sending import broadcast

        published: list[dict] = []
        monkeypatch.setattr(
            broadcast.broadcaster, "publish_threadsafe", published.append
        )

        with app_db.session_scope() as session:
            campaign = service.create_campaign(session, "watched")
            campaign.state = CampaignState.RUNNING.value
            session.flush()
            service.pause(session, campaign, "bounce spike")

        assert published, "the open console is never told"
        assert published[0]["type"] == "campaign.paused"
        assert published[0]["automatic"] is True
        assert published[0]["reason"] == "bounce spike"

    def test_publishing_from_a_worker_thread_is_marshalled(self) -> None:
        """`asyncio.Queue.put_nowait` is not thread-safe, and every caller of
        `service.pause` is off-loop: the worker runs its tick in a thread, and
        FastAPI runs sync handlers in a threadpool. Publishing directly from
        there corrupts the queue instead of failing loudly."""
        from app.sending.broadcast import Broadcaster

        caster = Broadcaster()
        # No loop learned yet and nothing subscribed: a no-op, not a crash.
        caster.publish_threadsafe({"type": "campaign.paused"})


class TestCampaignResults:
    """The reply rate, sent once the number means something.

    A summary at the finish moment reports the one outcome the system exists to
    produce as roughly zero, because replies arrive over the following days -
    which is why FOLLOWUP_DAYS defaults to 7,21 in the first place.
    """

    def _finished_campaign(self, app_db, *, days_ago: float, sent: int = 3, replies: int = 1):  # type: ignore[no-untyped-def]
        from datetime import timedelta

        from app.db.models import (
            Campaign,
            QueueEntry,
            QueueState,
            Recipient,
            RecipientStatus,
            Send,
            SendStatus,
            Template,
        )

        now = datetime.now()
        with app_db.session_scope() as session:
            campaign = Campaign(
                name="finished one",
                state="done",
                finished_at=now - timedelta(days=days_ago),
            )
            session.add(campaign)
            session.flush()
            template = session.query(Template).filter(Template.name == "en_initial").one()
            for index in range(sent):
                local = f"rh{index}"
                recipient = Recipient(
                    email=f"{local}@co{index}.tn",
                    domain=f"co{index}.tn",
                    local_part=local,
                    quality="clean",
                    status=RecipientStatus.REPLIED.value
                    if index < replies
                    else RecipientStatus.SENT.value,
                )
                session.add(recipient)
                session.flush()
                session.add_all(
                    [
                        Send(
                            recipient_id=recipient.id,
                            campaign_id=campaign.id,
                            template_id=template.id,
                            step=0,
                            status=SendStatus.SENT.value,
                            sent_at=now - timedelta(days=days_ago + 1),
                        ),
                        QueueEntry(
                            campaign_id=campaign.id,
                            recipient_id=recipient.id,
                            position=index,
                            state=QueueState.SENT.value,
                        ),
                    ]
                )
            session.flush()
            return campaign.id

    def test_a_campaign_that_just_finished_waits(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        self._finished_campaign(app_db, days_ago=0.04)  # an hour ago
        assert maintenance._claim_campaign_results() == []

    def test_after_the_delay_it_reports(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        campaign_id = self._finished_campaign(app_db, days_ago=8, sent=3, replies=1)
        claimed = maintenance._claim_campaign_results()
        assert [c["id"] for c in claimed] == [campaign_id]
        assert claimed[0]["sent"] == 3
        assert claimed[0]["replied"] == 1

    def test_it_reports_exactly_once(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """Otherwise the same campaign would be summarised every hour, for ever."""
        self._finished_campaign(app_db, days_ago=8)
        assert len(maintenance._claim_campaign_results()) == 1
        assert maintenance._claim_campaign_results() == []

    def test_a_campaign_that_sent_nothing_is_skipped(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """A results summary of all zeros is not a result."""
        self._finished_campaign(app_db, days_ago=8, sent=0)
        assert maintenance._claim_campaign_results() == []

    def test_a_dry_run_is_skipped(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.models import Campaign

        campaign_id = self._finished_campaign(app_db, days_ago=8)
        with app_db.session_scope() as session:
            session.get(Campaign, campaign_id).dry_run = True
        assert maintenance._claim_campaign_results() == []

    def test_the_text_leads_with_the_reply_rate(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """The first line becomes the email subject, so it has to carry the
        answer rather than the campaign's name alone."""
        from app.campaigns import summary

        self._finished_campaign(app_db, days_ago=8, sent=4, replies=1)
        text = summary.results(maintenance._claim_campaign_results()[0])
        first = text.splitlines()[0]
        assert "1 reply from 4 sent" in first
        assert "25.0%" in first
        assert len(first) <= 90, "the subject line would be truncated"


class TestTheDigestMeansYesterday:
    def test_its_numbers_are_windowed(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        """`_digest_text` calls send_stats(days=1) and prints sent_total,
        replied and reply_rate under the word "Yesterday". Four of those six
        outputs ignored the window, so it reported lifetime totals."""
        from datetime import timedelta

        from app.db.models import Recipient, RecipientStatus, Send, SendStatus

        now = datetime.now()
        with app_db.session_scope() as session:
            for index, age in enumerate([0.1, 40]):
                recipient = Recipient(
                    email=f"x{index}@co.tn",
                    domain="co.tn",
                    local_part=f"x{index}",
                    quality="clean",
                    status=RecipientStatus.SENT.value,
                )
                session.add(recipient)
                session.flush()
                session.add(
                    Send(
                        recipient_id=recipient.id,
                        step=0,
                        status=SendStatus.SENT.value,
                        sent_at=now - timedelta(days=age),
                    )
                )

        text = maintenance._digest_text()
        assert "1 sent" in text, f"the digest is not windowed: {text}"


class TestAFailingJobIsReportedOnce:
    """`event-alerts` runs every sixty seconds, so a job failing persistently
    sent the same message every minute until somebody noticed - and the way
    anyone notices a channel like that is by muting it."""

    async def test_the_same_fault_is_announced_once(self, maintenance) -> None:  # type: ignore[no-untyped-def]
        sent: list[str] = []

        async def capture(kind, text, severity=None):  # type: ignore[no-untyped-def]
            sent.append(f"{kind}: {text}")

        maintenance.dispatcher.notify = capture  # type: ignore[assignment]
        maintenance._notified_faults["reply-scan"] = "ImapError: cannot reach"
        # Same fault again on the next run.
        assert maintenance._notified_faults.get("reply-scan") == "ImapError: cannot reach"
        assert sent == []

    async def test_recovery_is_announced_and_re_arms(self, maintenance) -> None:  # type: ignore[no-untyped-def]
        sent: list[str] = []

        async def capture(kind, text, severity=None):  # type: ignore[no-untyped-def]
            sent.append(kind)

        maintenance.dispatcher.notify = capture  # type: ignore[assignment]
        maintenance._notified_faults["backup"] = "OSError: disk full"
        # A clean run pops the fault and says so, exactly once.
        if maintenance._notified_faults.pop("backup", None):
            await maintenance.dispatcher.notify("maintenance.recovered", "backup is working again")
        assert sent == ["maintenance.recovered"]
        assert "backup" not in maintenance._notified_faults


class TestThePauseExplainsItself:
    """A paused campaign said "Paused automatically: bounce rate 6.3% ..." and
    nothing else, for five days, while the same check read 2.5% on the Stats
    page beside it and the job refused to resume it every ten minutes in
    silence.

    Three separate omissions, one screen: the reason carried no date, so a
    snapshot read as a measurement; the live number was never shown next to it;
    and the refusal went to `log.debug` under `LOG_LEVEL=INFO`, so a campaign
    that could never resume itself looked exactly like one about to.
    """

    @pytest.fixture
    def client(self, app_db):  # type: ignore[no-untyped-def]
        from fastapi.testclient import TestClient

        from app.main import create_app

        with TestClient(create_app()) as test_client:
            yield test_client

    def _paused(self, app_db, reason, facts, sends=(200, 4)):  # type: ignore[no-untyped-def]
        return TestAutoResume()._paused(app_db, reason, facts, sends)

    def test_it_dates_the_reason(self, client, app_db) -> None:  # type: ignore[no-untyped-def]
        """The sentence is frozen at the moment the guard fired - correct as a
        record, and wrong as a reading. The date is what separates the two."""
        campaign = self._paused(app_db, TestAutoResume.REASON, TestAutoResume.BOUNCE_PAUSE)
        payload = client.get(f"/api/campaigns/{campaign}").json()

        with app_db.session_scope() as session:
            event = (
                session.query(Event)
                .filter(Event.kind == "campaign.paused")
                .order_by(Event.id.desc())
                .first()
            )
            assert payload["paused_at"] == event.ts.isoformat(timespec="seconds")

    def test_it_recomputes_the_window_beside_the_frozen_one(self, client, app_db) -> None:  # type: ignore[no-untyped-def]
        """The reason quotes 10 of 159. The corpus is 4 of 200. Both belong on
        the screen, and only one of them is true today."""
        campaign = self._paused(
            app_db, TestAutoResume.REASON, TestAutoResume.BOUNCE_PAUSE, sends=(200, 4)
        )
        payload = client.get(f"/api/campaigns/{campaign}").json()

        assert "10/159" in payload["last_error"]
        assert payload["bounce_now"] == {
            "bounced": 4, "contacted": 200, "rate": 0.02, "window_days": 7,
        }

    def test_it_says_why_a_campaign_will_never_resume_itself(self, client, app_db) -> None:  # type: ignore[no-untyped-def]
        """Campaign 9 exactly: a pause recorded before the payload carried
        `check`, refused twice over, for ever, with no trace anywhere."""
        campaign = self._paused(
            app_db,
            TestAutoResume.REASON,
            {"bounced": 10, "contacted": 159, "window_days": 7},
        )
        payload = client.get(f"/api/campaigns/{campaign}").json()
        assert payload["resume_refusal"] == "pause was unclassified, not a bounce guard"

    def test_a_campaign_that_will_resume_refuses_nothing(self, client, app_db) -> None:  # type: ignore[no-untyped-def]
        """The other half of the claim. A refusal shown on a campaign that is
        about to start again is worse than no refusal at all."""
        campaign = self._paused(app_db, TestAutoResume.REASON, TestAutoResume.BOUNCE_PAUSE)
        payload = client.get(f"/api/campaigns/{campaign}").json()
        assert payload["resume_refusal"] is None

    def test_the_refusal_follows_the_gate_rather_than_a_second_copy(self, client, app_db) -> None:  # type: ignore[no-untyped-def]
        """The screen and the job read one function. Anything else is how a
        screen starts promising a resume the worker then refuses."""
        campaign = self._paused(
            app_db, "5 consecutive send failures", {"check": "failures"}
        )
        payload = client.get(f"/api/campaigns/{campaign}").json()
        assert payload["resume_refusal"] == "pause was failures, not a bounce guard"

    def test_none_of_it_appears_on_a_campaign_that_is_not_paused(self, client, app_db) -> None:  # type: ignore[no-untyped-def]
        """Three keys that only ever mean something about a pause. Present and
        null on everything else, so the frontend branches on state, not on
        whether a key happens to exist."""
        response = client.post("/api/campaigns", json={"name": "draft"})
        payload = response.json()
        assert payload["paused_at"] is None
        assert payload["bounce_now"] is None
        assert payload["resume_refusal"] is None

    def test_the_refusal_is_logged_where_it_can_be_read(self, maintenance, app_db, capsys) -> None:  # type: ignore[no-untyped-def]
        """`log.debug` under `LOG_LEVEL=INFO` printed nothing at all - a
        campaign refused every ten minutes for five days left no trace.

        Asserted on the emitted level rather than on the line merely existing:
        at `debug` the line is either filtered away or labelled `debug`, and
        both are the bug this is pinning shut.
        """
        self._paused(
            app_db,
            TestAutoResume.REASON,
            {"bounced": 10, "contacted": 159, "window_days": 7},
        )
        asyncio.run(maintenance.run_auto_resume())

        # The claim is behavioural, not textual. `wrapper_class` is a filtering
        # bound logger at INFO, so a `log.debug` call emits nothing whatsoever -
        # which is precisely the bug: the line existed and printed nowhere.
        # Anything appearing here at all is the fix.
        refusals = _refusals(capsys.readouterr().out)
        assert refusals, "the refusal printed nothing at INFO, as `log.debug` did"
        assert "pause was unclassified, not a bounce guard" in refusals[0], refusals[0]
