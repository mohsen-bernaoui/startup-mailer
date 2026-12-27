"""Configuration, validated once at boot.

Every value that could stop a send is checked here rather than at 2am on the
hundredth message.  A missing app password, an unreadable resume or a daily cap
above the hard ceiling stops the container from starting, with a message saying
which.
"""

from __future__ import annotations

import re
from datetime import time
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

#: Gmail's own limit is around 500 recipients a day on a free account, and
#: sustained bulk sending gets accounts suspended well before that.  Nothing in
#: this application will send more than this in a day, whatever the config says.
HARD_DAILY_CEILING = 400

#: Below this, sends look automated even to a lenient filter.
MIN_DELAY_SECONDS = 30

WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_WINDOW_RE = re.compile(r"^(?P<start>\d{1,2}:\d{2})\s*-\s*(?P<end>\d{1,2}:\d{2})$")

#: Notification channels.  ``email`` needs no third-party account at all - it
#: reuses the Gmail App Password already required for sending.
NOTIFY_BACKENDS = ("none", "email", "callmebot", "twilio", "meta")

#: SQLAlchemy backends this application could plausibly run on.  Anything else
#: in ``DATABASE_URL`` is a typo, and the failure it produces otherwise -
#: ``NoSuchModuleError: Can't load plugin: sqlalchemy.dialects:localhost`` - says
#: nothing about how to fix it.
KNOWN_DB_BACKENDS = ("postgresql", "sqlite", "mysql", "mariadb")

#: The canonical URL, quoted in error messages so the fix is copy-pasteable.
EXAMPLE_DB_URL = "postgresql+psycopg://user:password@db:5432/mailer"

#: Set on every notification message so the inbox scanner can recognise our own
#: mail rather than inferring it from the sender.
NOTIFICATION_HEADER = "X-Mailer-Notification"


class ConfigError(RuntimeError):
    """Raised at boot for a configuration that cannot work."""


def parse_time(value: str) -> time:
    hours, minutes = value.strip().split(":")
    return time(hour=int(hours), minute=int(minutes))


def parse_window(value: str) -> tuple[time, time]:
    match = _WINDOW_RE.match(value.strip())
    if match is None:
        raise ValueError(f"expected a window like '09:00-17:00', got {value!r}")
    return parse_time(match.group("start")), parse_time(match.group("end"))


def parse_weekdays(value: str) -> tuple[int, ...]:
    """``"mon,tue,wed"`` -> ``(0, 1, 2)``, matching ``date.weekday()``."""
    days: list[int] = []
    for part in value.split(","):
        name = part.strip().lower()[:3]
        if not name:
            continue
        if name not in WEEKDAY_NAMES:
            raise ValueError(f"unknown weekday {part!r}")
        days.append(WEEKDAY_NAMES.index(name))
    if not days:
        raise ValueError("at least one weekday is required")
    return tuple(sorted(set(days)))


def parse_notify_backends(value: str) -> tuple[str, ...]:
    """``"email,callmebot"`` -> ``("email", "callmebot")``.

    A list rather than a single choice because the channels have different
    failure modes: CallMeBot is a free best-effort service that can stop
    answering without warning, while email reuses credentials the application
    already cannot run without.  Configuring both means one going quiet does not
    take the notifications with it.

    Order is preserved and duplicates dropped; ``none`` anywhere collapses the
    whole list, since asking for "no notifications and also email" is a mistake
    worth catching rather than guessing at.
    """
    names: list[str] = []
    for part in value.split(","):
        name = part.strip().lower()
        if not name:
            continue
        if name not in NOTIFY_BACKENDS:
            raise ValueError(
                f"unknown notify backend {part.strip()!r}; "
                f"expected one or more of {', '.join(NOTIFY_BACKENDS)}"
            )
        if name not in names:
            names.append(name)

    if not names or "none" in names:
        return ()
    return tuple(names)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    # --- identity ----------------------------------------------------------
    gmail_user: str = ""
    gmail_app_password: str = ""
    sender_name: str = "Mohsen Bernaoui"
    target_role: str = "Software Engineer"
    reply_to: str = ""
    # Outside DATA_DIR on purpose.  Mounting a single read-only file *inside*
    # another bind mount is fragile on Docker Desktop, and putting the CV in the
    # writable data directory made people look for it on the host, where it has
    # never existed.
    resume_path: Path = Path("/app/cv/resume.pdf")
    #: A second CV, attached by templates whose name starts with ``ai_``.
    #: Unset means every template sends ``resume_path``.
    resume_path_ai: Path | None = None

    # --- database ----------------------------------------------------------
    database_url: str = "postgresql+psycopg://mailer:mailer@db:5432/mailer"
    # Read only so the two can be compared: these three create the database in
    # the ``db`` container, ``database_url`` connects to it, and a silent
    # disagreement between them looks like a wrong password with no clue why.
    postgres_user: str = ""
    postgres_password: str = ""
    postgres_db: str = ""

    # --- paths -------------------------------------------------------------
    input_dir: Path = Path("/app/inputs")
    data_dir: Path = Path("/app/data")

    # --- pacing ------------------------------------------------------------
    tz: str = "Africa/Tunis"
    daily_cap: int = Field(default=200, ge=1)
    warmup_enabled: bool = True
    default_daily_quota: int = Field(default=50, ge=1)
    default_send_window: str = "09:00-17:00"
    default_weekdays: str = "mon,tue,wed,thu,fri"
    default_delay_seconds: int = Field(default=90, ge=MIN_DELAY_SECONDS)
    default_batch_size: int = Field(default=5, ge=1, le=25)
    default_batch_pause_minutes: int = Field(default=15, ge=2)
    jitter: float = Field(default=0.3, ge=0.0, le=0.9)
    max_per_domain_per_campaign: int = Field(default=2, ge=1, le=5)
    one_email_per_domain: bool = False
    include_suspect_by_default: bool = False
    confirm_threshold: int = Field(default=100, ge=1)

    #: Let a campaign the bounce guard stopped start itself again, once the rate
    #: it was stopped for has come back under the line.
    #:
    #: On by default, because a pause that only a person can lift means a bad
    #: week costs however long it takes you to notice it ended. Off is the switch
    #: for turning autonomous sending back off without a deploy - and it is worth
    #: having, because this is the one thing here that puts mail on the wire with
    #: nobody watching. What it will and will not clear is in
    #: ``maintenance.run_auto_resume``; it never touches a pause you made, or one
    #: caused by anything other than the bounce rate.
    auto_resume_enabled: bool = True

    # --- follow-ups --------------------------------------------------------
    followup_enabled: bool = True
    followup_days: str = "7,21"

    # --- inbox -------------------------------------------------------------
    imap_enabled: bool = True
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    bounce_scan_interval_minutes: int = Field(default=60, ge=5)
    reply_scan_interval_minutes: int = Field(default=15, ge=5)
    #: How often to re-ask DNS which domains can receive mail. The sweep
    #: only re-checks answers that have gone stale, so a short interval
    #: costs a handful of lookups rather than four thousand.
    domain_check_interval_hours: int = Field(default=3, ge=1)

    # --- notifications -----------------------------------------------------
    #: One or more channels, comma-separated: ``email,callmebot``.  Kept as a
    #: string rather than a list so a plain ``NOTIFY_BACKEND=callmebot`` keeps
    #: working exactly as before; use :attr:`notify_backends` to read it.
    notify_backend: str = "none"
    whatsapp_to: str = ""
    notify_min_interval_seconds: int = Field(default=60, ge=1)
    notify_quiet_hours: str = "22:00-08:00"
    callmebot_apikey: str = ""
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_whatsapp_from: str = ""
    meta_phone_number_id: str = ""
    meta_access_token: str = ""

    # --- ops ---------------------------------------------------------------
    log_level: str = "INFO"
    log_json: bool = True
    backup_retention_days: int = Field(default=14, ge=1)

    # --- validation --------------------------------------------------------

    @field_validator("daily_cap")
    @classmethod
    def _cap_under_ceiling(cls, value: int) -> int:
        if value > HARD_DAILY_CEILING:
            raise ValueError(
                f"daily_cap {value} exceeds the hard ceiling of {HARD_DAILY_CEILING}. "
                "Gmail suspends personal accounts for volumes near their ~500/day limit."
            )
        return value

    @field_validator("resume_path_ai", mode="before")
    @classmethod
    def _blank_means_unset(cls, value: object) -> object:
        # ``Path("")`` is the working directory, which would read as a broken CV.
        return None if value == "" else value

    @field_validator("notify_backend")
    @classmethod
    def _known_backend(cls, value: str) -> str:
        value = value.strip().lower() or "none"
        parse_notify_backends(value)  # raises with the offending name
        return value

    @field_validator("database_url")
    @classmethod
    def _usable_database_url(cls, value: str) -> str:
        """Catch the dialect typo here rather than at the first query.

        ``localhost://user:pass@db:5432/mailer`` looks reasonable and is not: the
        part before ``://`` names the *driver*, not the host.  SQLAlchemy accepts
        it happily and then fails, much later, with a message about plugins.
        """
        value = value.strip()
        if not value:
            raise ValueError(f"DATABASE_URL is empty; expected something like {EXAMPLE_DB_URL}")
        try:
            url = make_url(value)
        except ArgumentError as exc:
            raise ValueError(f"DATABASE_URL could not be parsed: {exc}") from exc

        backend = url.get_backend_name()
        if backend not in KNOWN_DB_BACKENDS:
            raise ValueError(
                f"DATABASE_URL starts with {url.drivername!r}, which is not a database "
                f"driver. The scheme names the driver, not the host - the host goes "
                f"after '@'. Expected one of {', '.join(KNOWN_DB_BACKENDS)}, "
                f"for example: {EXAMPLE_DB_URL}"
            )
        return value

    @field_validator("tz")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value

    @model_validator(mode="after")
    def _parse_compound_fields(self) -> Settings:
        parse_window(self.default_send_window)
        parse_window(self.notify_quiet_hours)
        parse_weekdays(self.default_weekdays)
        self.followup_offsets()
        self._reject_localhost_in_container()
        return self

    def _reject_localhost_in_container(self) -> None:
        """Inside the container, ``localhost`` is the container itself.

        Postgres runs in a *separate* container reachable by its compose service
        name, so a localhost URL here is the same mistake as a missing dialect,
        only better disguised: it parses, connects to nothing, and reports a
        refused connection that looks like the database being down.
        """
        if self.data_dir != Path("/app/data"):
            return  # not the containerised layout; the user knows their network
        host = (make_url(self.database_url).host or "").lower()
        if host in ("localhost", "127.0.0.1", "::1"):
            raise ValueError(
                f"DATABASE_URL points at {host!r}, which inside the container means "
                "the container itself. Postgres runs as a separate service - use the "
                "compose service name as the host, for example: " + EXAMPLE_DB_URL
            )

    # --- derived -----------------------------------------------------------

    @property
    def notify_backends(self) -> tuple[str, ...]:
        """The configured channels, in order.  Empty means notifications off."""
        return parse_notify_backends(self.notify_backend)

    @property
    def notification_recipient(self) -> str:
        """Where notification email goes.  ``REPLY_TO`` is where you already read
        replies, so it is the right inbox by definition."""
        return self.reply_to or self.gmail_user

    @property
    def timezone(self) -> ZoneInfo:
        return ZoneInfo(self.tz)

    @property
    def send_window(self) -> tuple[time, time]:
        return parse_window(self.default_send_window)

    @property
    def quiet_hours(self) -> tuple[time, time]:
        return parse_window(self.notify_quiet_hours)

    @property
    def weekdays(self) -> tuple[int, ...]:
        return parse_weekdays(self.default_weekdays)

    def followup_offsets(self) -> tuple[int, ...]:
        days = tuple(int(p) for p in self.followup_days.split(",") if p.strip())
        if any(d <= 0 for d in days):
            raise ValueError("followup_days must be positive day offsets")
        return days

    def resume_for(self, template_name: str) -> Path:
        """The CV that goes with a template.  The file's own name is what the
        recipient sees on the attachment."""
        if self.resume_path_ai is not None and template_name.startswith("ai_"):
            return self.resume_path_ai
        return self.resume_path

    @property
    def preview_dir(self) -> Path:
        return self.data_dir / "preview"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def suppression_file(self) -> Path:
        return self.data_dir / "suppression.txt"

    @property
    def report_file(self) -> Path:
        return self.data_dir / "emails_db.json"

    # --- boot check --------------------------------------------------------

    def check_ready_to_send(self) -> list[str]:
        """Problems that genuinely stop a live send.  Empty means good to go.

        Reported rather than raised, so the UI can show a checklist and a dry
        run can still work with an incomplete setup.

        Deliberately narrow: only things without which a message cannot be
        delivered.  Notification problems belong in :meth:`check_warnings` - this
        list gates campaign approval, and an unconfigured WhatsApp key used to
        refuse approval of a campaign that would have sent perfectly well.  A
        notification is a convenience; it is never a precondition for the job the
        application exists to do.
        """
        problems: list[str] = []
        if not self.gmail_user:
            problems.append("GMAIL_USER is not set")
        if not self.gmail_app_password:
            problems.append("GMAIL_APP_PASSWORD is not set (needs a 16-char Gmail App Password)")
        elif len(self.gmail_app_password.replace(" ", "")) != 16:
            problems.append(
                "GMAIL_APP_PASSWORD does not look like an App Password "
                "(expected 16 characters; a normal account password will be rejected by Gmail)"
            )
        # ``is_file`` rather than ``exists``: a bind mount whose host source is
        # missing appears as a *directory*, which passes an existence check and
        # then raises IsADirectoryError when the message is assembled.
        for resume in (self.resume_path, self.resume_path_ai):
            if resume is None:
                continue
            if not resume.exists():
                problems.append(f"resume not found at {resume}")
            elif not resume.is_file():
                problems.append(
                    f"{resume} is a directory, not a file - the bind mount "
                    "source is probably missing"
                )
            elif resume.stat().st_size == 0:
                problems.append(f"resume at {resume} is empty")
        return problems

    def check_warnings(self) -> list[str]:
        """Things worth knowing that must never block a send.

        Shown on the dashboard beside the blockers, styled differently. A channel
        listed in ``NOTIFY_BACKEND`` but missing its credentials is silently dead,
        which is worth saying out loud - but the campaign still runs.
        """
        warnings: list[str] = []
        for problem in (self.notifier_problems(name) for name in self.notify_backends):
            if problem:
                warnings.append(problem)
        if not self.notify_backends:
            warnings.append(
                "notifications are off (NOTIFY_BACKEND=none) - nothing will tell you "
                "about a reply, a bounce spike or a stalled campaign"
            )

        warnings.extend(self._database_credential_warnings())
        return warnings

    def notifier_problems(self, backend: str) -> str:
        """Why this channel cannot send, or ``""``.

        One place for the question, because both the warning list and
        ``build_notifier`` need the answer and they must not disagree about which
        channels are live.
        """
        if backend == "email" and not (self.gmail_user and self.gmail_app_password):
            return "notify backend 'email' needs GMAIL_USER and GMAIL_APP_PASSWORD"
        if backend == "callmebot" and not (self.callmebot_apikey and self.whatsapp_to):
            return (
                "notify backend 'callmebot' is unconfigured: CALLMEBOT_APIKEY/WHATSAPP_TO "
                "are unset. Pairing is manual - WhatsApp 'I allow callmebot to send me "
                "messages' to +34 621 331 709 and paste the key it replies with"
            )
        if backend == "twilio" and not (
            self.twilio_account_sid and self.twilio_auth_token and self.twilio_whatsapp_from
        ):
            return "notify backend 'twilio' is unconfigured: its credentials are incomplete"
        if backend == "meta" and not (self.meta_phone_number_id and self.meta_access_token):
            return "notify backend 'meta' is unconfigured: its credentials are incomplete"
        return ""

    def _database_credential_warnings(self) -> list[str]:
        """A mismatch between ``DATABASE_URL`` and ``POSTGRES_*`` surfaces as a
        bare authentication failure with nothing pointing at the cause.

        A warning rather than an error: pointing at an external database with
        different credentials is legitimate, and only the compose-managed case
        can be wrong here.
        """
        url = make_url(self.database_url)
        if url.get_backend_name() != "postgresql" or not self.postgres_user:
            return []

        mismatches = []
        if url.username and url.username != self.postgres_user:
            mismatches.append(f"user {url.username!r} vs POSTGRES_USER {self.postgres_user!r}")
        if self.postgres_password and url.password and url.password != self.postgres_password:
            mismatches.append("password differs from POSTGRES_PASSWORD")
        if url.database and self.postgres_db and url.database != self.postgres_db:
            mismatches.append(f"database {url.database!r} vs POSTGRES_DB {self.postgres_db!r}")
        if not mismatches:
            return []
        return [
            "DATABASE_URL disagrees with the POSTGRES_* variables that create the "
            "database (" + "; ".join(mismatches) + "). If Postgres runs in compose, "
            "these must match or authentication will fail."
        ]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
