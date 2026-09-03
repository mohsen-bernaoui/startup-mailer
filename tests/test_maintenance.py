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
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from app.db.models import Event
from app.maintenance import Maintenance
from app.notify import NotificationDispatcher
from app.notify.null import NullNotifier
from app.settings import get_settings


@pytest.fixture
def maintenance(app_db):  # type: ignore[no-untyped-def]
    return Maintenance(get_settings(), NotificationDispatcher(NullNotifier()))


class TestBackup:
    def test_a_sqlite_database_is_copied(self, maintenance, tmp_path) -> None:  # type: ignore[no-untyped-def]
        path = maintenance.write_backup()
        assert path is not None, "no backup was written"
        assert path.exists() and path.stat().st_size > 0
        assert path.name == f"sender-{date.today().isoformat()}.db"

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
    def test_high_and_critical_events_are_claimed_once(self, maintenance, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            session.add(Event(kind="a", message="critical thing", level="critical"))
            session.add(Event(kind="b", message="high thing", level="high"))
            session.add(Event(kind="c", message="routine", level="info"))

        first = maintenance._claim_event_alerts()
        assert {kind for kind, _, _ in first} == {"a", "b"}, "info was announced, or high was not"

        # `notified` is what stops the same alert going out every minute.
        assert maintenance._claim_event_alerts() == []

    def test_nothing_pending_is_not_an_error(self, maintenance) -> None:  # type: ignore[no-untyped-def]
        assert maintenance._claim_event_alerts() == []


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
