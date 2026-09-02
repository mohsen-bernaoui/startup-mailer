"""Configuration validation, and the line between a blocker and a warning.

Both halves of this file exist because of one real ``.env``: a ``DATABASE_URL``
whose scheme was ``localhost://`` (which fails much later, with a message about
SQLAlchemy plugins), and a ``NOTIFY_BACKEND=callmebot`` with no key - which was
refusing to approve campaigns that would have sent perfectly well.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.settings import EXAMPLE_DB_URL, Settings, parse_notify_backends


def _settings(**overrides: object) -> Settings:
    """Settings with the containerised defaults, ignoring the developer's own
    ``.env`` so these assertions do not depend on the machine."""
    base: dict[str, object] = {
        "database_url": "postgresql+psycopg://mailer:pw@db:5432/mailer",
        "data_dir": Path("/app/data"),
        "gmail_user": "me@gmail.com",
        "gmail_app_password": "abcdefghijklmnop",
        "notify_backend": "none",
        "postgres_user": "",
        "postgres_password": "",
        "postgres_db": "",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


class TestDatabaseUrl:
    def test_a_scheme_that_is_not_a_driver_is_refused(self) -> None:
        """``localhost://user:pw@db:5432/mailer`` looks reasonable and is not:
        the scheme names the driver, and this one names a host."""
        with pytest.raises(ValueError) as exc:
            _settings(database_url="localhost://postgres:pw@db:5432/mailer")
        message = str(exc.value)
        assert "not a database driver" in message
        # The message must carry the fix, not just the diagnosis.
        assert EXAMPLE_DB_URL in message

    def test_an_empty_url_is_refused(self) -> None:
        with pytest.raises(ValueError, match="DATABASE_URL is empty"):
            _settings(database_url="")

    @pytest.mark.parametrize(
        "url",
        [
            "postgresql+psycopg://mailer:pw@db:5432/mailer",
            "postgresql://mailer:pw@db:5432/mailer",
            "sqlite:///./dev.db",
        ],
    )
    def test_real_drivers_are_accepted(self, url: str) -> None:
        assert _settings(database_url=url).database_url == url

    def test_localhost_inside_the_container_is_refused(self) -> None:
        """It parses, connects to nothing, and reports a refused connection that
        reads as the database being down."""
        with pytest.raises(ValueError, match="the container itself"):
            _settings(database_url="postgresql+psycopg://mailer:pw@localhost:5432/mailer")

    def test_localhost_outside_the_container_is_allowed(self) -> None:
        """Running the app directly against a local Postgres is legitimate."""
        settings = _settings(
            database_url="postgresql+psycopg://mailer:pw@localhost:5432/mailer",
            data_dir=Path("./data"),
        )
        assert "localhost" in settings.database_url

    def test_sqlite_has_no_host_to_check(self) -> None:
        assert _settings(database_url="sqlite:///./dev.db").data_dir == Path("/app/data")


class TestBlockersAndWarnings:
    def test_a_missing_whatsapp_key_does_not_block_sending(self) -> None:
        """This is the whole point of the split. A notification channel is a
        convenience; it must never be a precondition for delivering mail."""
        settings = _settings(notify_backend="callmebot", resume_path=_a_real_file())
        assert settings.check_ready_to_send() == []
        assert any("callmebot" in w for w in settings.check_warnings())

    def test_a_missing_app_password_does_block_sending(self) -> None:
        settings = _settings(gmail_app_password="", resume_path=_a_real_file())
        assert any("GMAIL_APP_PASSWORD" in p for p in settings.check_ready_to_send())

    def test_a_missing_resume_blocks_sending(self) -> None:
        settings = _settings(resume_path=Path("/nowhere/resume.pdf"))
        assert any("resume not found" in p for p in settings.check_ready_to_send())

    def test_notifications_off_is_worth_saying(self) -> None:
        settings = _settings(notify_backend="none", resume_path=_a_real_file())
        assert any("notifications are off" in w for w in settings.check_warnings())
        assert settings.check_ready_to_send() == []

    def test_a_configured_channel_produces_no_warning(self) -> None:
        settings = _settings(
            notify_backend="email", resume_path=_a_real_file(), reply_to="me@gmail.com"
        )
        assert not [w for w in settings.check_warnings() if "notify backend" in w]


class TestDatabaseCredentialMismatch:
    def test_a_disagreement_is_reported(self) -> None:
        """A mismatch here surfaces as a bare authentication failure with nothing
        pointing at the cause."""
        settings = _settings(
            database_url="postgresql+psycopg://mailer:pw@db:5432/mailer",
            postgres_user="postgres",
            postgres_password="pw",
            postgres_db="mailer",
            resume_path=_a_real_file(),
        )
        assert any("DATABASE_URL disagrees" in w for w in settings.check_warnings())

    def test_agreement_is_silent(self) -> None:
        settings = _settings(
            database_url="postgresql+psycopg://postgres:pw@db:5432/mailer",
            postgres_user="postgres",
            postgres_password="pw",
            postgres_db="mailer",
            resume_path=_a_real_file(),
        )
        assert not [w for w in settings.check_warnings() if "DATABASE_URL" in w]

    def test_it_never_blocks(self) -> None:
        """Pointing at an external database with different credentials is
        legitimate, so this can only ever be advice."""
        settings = _settings(
            postgres_user="someone-else",
            resume_path=_a_real_file(),
        )
        assert settings.check_ready_to_send() == []


class TestNotifyBackendParsing:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("callmebot", ("callmebot",)),
            ("email,callmebot", ("email", "callmebot")),
            ("  email , callmebot  ", ("email", "callmebot")),
            ("email,email", ("email",)),
            ("none", ()),
            ("", ()),
            ("email,none", ()),
        ],
    )
    def test_forms(self, raw: str, expected: tuple[str, ...]) -> None:
        assert parse_notify_backends(raw) == expected

    def test_an_unknown_name_is_named_in_the_error(self) -> None:
        with pytest.raises(ValueError, match="carrier-pigeon"):
            parse_notify_backends("email,carrier-pigeon")


def _a_real_file() -> Path:
    """Any existing non-empty file: the resume check is not what is under test."""
    return Path(__file__)
