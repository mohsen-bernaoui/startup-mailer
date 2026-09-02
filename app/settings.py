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

#: Gmail's own limit is around 500 recipients a day on a free account, and
#: sustained bulk sending gets accounts suspended well before that.  Nothing in
#: this application will send more than this in a day, whatever the config says.
HARD_DAILY_CEILING = 400

#: Below this, sends look automated even to a lenient filter.
MIN_DELAY_SECONDS = 30

WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_WINDOW_RE = re.compile(r"^(?P<start>\d{1,2}:\d{2})\s*-\s*(?P<end>\d{1,2}:\d{2})$")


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
    resume_path: Path = Path("/app/data/resume.pdf")

    # --- database ----------------------------------------------------------
    database_url: str = "postgresql+psycopg://mailer:mailer@db:5432/mailer"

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

    # --- follow-ups --------------------------------------------------------
    followup_enabled: bool = True
    followup_days: str = "7,21"

    # --- inbox -------------------------------------------------------------
    imap_enabled: bool = True
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    bounce_scan_interval_minutes: int = Field(default=60, ge=5)
    reply_scan_interval_minutes: int = Field(default=15, ge=5)

    # --- notifications -----------------------------------------------------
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

    @field_validator("notify_backend")
    @classmethod
    def _known_backend(cls, value: str) -> str:
        value = value.strip().lower() or "none"
        allowed = {"none", "callmebot", "twilio", "meta"}
        if value not in allowed:
            raise ValueError(f"notify_backend must be one of {sorted(allowed)}, got {value!r}")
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
        return self

    # --- derived -----------------------------------------------------------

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
        """Problems that would stop a live send.  Empty means good to go.

        Reported rather than raised, so the UI can show a checklist and a dry
        run can still work with an incomplete setup.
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
        if not self.resume_path.exists():
            problems.append(f"resume not found at {self.resume_path}")
        elif not self.resume_path.is_file():
            problems.append(
                f"{self.resume_path} is a directory, not a file - the bind mount "
                "source is probably missing"
            )
        elif self.resume_path.stat().st_size == 0:
            problems.append(f"resume at {self.resume_path} is empty")
        if self.notify_backend == "callmebot" and not (self.callmebot_apikey and self.whatsapp_to):
            problems.append(
                "notify_backend is callmebot but CALLMEBOT_APIKEY/WHATSAPP_TO are unset"
            )
        if self.notify_backend == "twilio" and not (
            self.twilio_account_sid and self.twilio_auth_token and self.twilio_whatsapp_from
        ):
            problems.append("notify_backend is twilio but its credentials are incomplete")
        if self.notify_backend == "meta" and not (
            self.meta_phone_number_id and self.meta_access_token
        ):
            problems.append("notify_backend is meta but its credentials are incomplete")
        return problems


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
