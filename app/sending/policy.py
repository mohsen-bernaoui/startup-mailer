"""Every "should I send this, now?" decision, in one testable place.

Splitting this out from the worker matters because these rules are the account's
safety margin, and a rule buried in a loop is a rule nobody tests.  The worker
asks; this module answers, and it can answer without a network, a clock or a
mailbox.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path

from app.campaigns.schedule import warmup_quota
from app.settings import HARD_DAILY_CEILING, parse_time, parse_weekdays

#: Addresses that reach a robot, an abuse desk, or nobody.  Mailing these does
#: nothing except damage sender reputation.
BLOCKED_LOCAL_PARTS = frozenset(
    {
        "noreply",
        "no-reply",
        "donotreply",
        "do-not-reply",
        "postmaster",
        "mailer-daemon",
        "abuse",
        "spam",
        "webmaster",
        "hostmaster",
        "root",
        "bounce",
        "bounces",
        "unsubscribe",
    }
)


@dataclass(frozen=True, slots=True)
class Verdict:
    allowed: bool
    reason: str = ""
    retry_after_seconds: int | None = None

    def __bool__(self) -> bool:
        return self.allowed


ALLOW = Verdict(True)


@dataclass(slots=True)
class Suppression:
    """User-maintained exclusions: whole addresses or whole domains.

    Read from ``data/suppression.txt``, one entry per line; a line starting with
    ``@`` blocks the entire domain.  Reloaded on change so it can be edited while
    a campaign runs.
    """

    path: Path
    _emails: set[str] = None  # type: ignore[assignment]
    _domains: set[str] = None  # type: ignore[assignment]
    _mtime: float = 0.0

    def __post_init__(self) -> None:
        self._emails = set()
        self._domains = set()
        self.reload()

    def reload(self) -> None:
        self._emails = set()
        self._domains = set()
        if not self.path.exists():
            return
        self._mtime = self.path.stat().st_mtime
        for line in self.path.read_text(encoding="utf-8").splitlines():
            entry = line.strip().lower()
            if not entry or entry.startswith("#"):
                continue
            if entry.startswith("@"):
                self._domains.add(entry.lstrip("@"))
            elif "@" in entry:
                self._emails.add(entry)
            else:
                self._domains.add(entry)

    def _refresh_if_changed(self) -> None:
        if self.path.exists() and self.path.stat().st_mtime != self._mtime:
            self.reload()

    def blocks(self, email: str) -> bool:
        self._refresh_if_changed()
        email = email.lower()
        domain = email.split("@")[-1]
        return email in self._emails or domain in self._domains


def is_blocked_address(email: str, own_address: str = "") -> str:
    """Return a reason to skip, or ``""`` to allow."""
    email = email.strip().lower()
    if own_address and email == own_address.strip().lower():
        return "own address"
    local = email.split("@")[0]
    base = local.split("+")[0]
    if base in BLOCKED_LOCAL_PARTS:
        return f"role address ({base})"
    return ""


def in_send_window(now: datetime, window_start: str, window_end: str, weekdays: str) -> Verdict:
    allowed_days = parse_weekdays(weekdays)
    if now.weekday() not in allowed_days:
        return Verdict(False, reason=f"outside send days ({weekdays})")
    start, end = parse_time(window_start), parse_time(window_end)
    if _within(now.time(), start, end):
        return ALLOW
    return Verdict(False, reason=f"outside send window ({window_start}-{window_end})")


def _within(now: time, start: time, end: time) -> bool:
    if start <= end:
        return start <= now < end
    return now >= start or now < end


def seconds_until_window(now: datetime, window_start: str, weekdays: str) -> int:
    """How long to idle before the next open window.  Capped so the worker still
    wakes periodically to notice a config change or a new campaign."""
    allowed_days = parse_weekdays(weekdays)
    start = parse_time(window_start)
    candidate = datetime.combine(now.date(), start, tzinfo=now.tzinfo)
    if candidate <= now:
        candidate = datetime.combine(now.date() + timedelta(days=1), start, tzinfo=now.tzinfo)
    while candidate.weekday() not in allowed_days:
        candidate = datetime.combine(
            candidate.date() + timedelta(days=1), start, tzinfo=now.tzinfo
        )
    return max(60, min(int((candidate - now).total_seconds()), 3600))


def daily_allowance(
    *,
    campaign_quota: int,
    settings_cap: int,
    sent_today: int,
    sending_day_index: int,
    warmup_enabled: bool,
) -> Verdict:
    """Whether another message fits in today's budget.

    Three ceilings apply and the lowest wins: the campaign's own quota, the
    configured ``DAILY_CAP``, and the warm-up ladder for a young account.
    """
    ceiling = min(campaign_quota, settings_cap, HARD_DAILY_CEILING)
    ceiling = warmup_quota(sending_day_index, ceiling, warmup_enabled)
    if sent_today >= ceiling:
        return Verdict(
            False,
            reason=f"daily allowance reached ({sent_today}/{ceiling})",
            retry_after_seconds=None,
        )
    return ALLOW


def per_domain_allowed(sent_to_domain: int, cap: int) -> Verdict:
    if sent_to_domain >= cap:
        return Verdict(False, reason=f"per-company cap reached ({sent_to_domain}/{cap})")
    return ALLOW


#: Module-level default so callers can inject a seeded Random in tests.
_DEFAULT_RNG = random.Random()


def next_delay_seconds(base_delay: int, jitter: float, rng: random.Random | None = None) -> float:
    """Randomise the gap between messages.

    A metronome is the single most machine-looking thing a mailbox can do, so the
    interval is spread around the configured delay rather than held exactly.
    """
    generator = rng if rng is not None else _DEFAULT_RNG
    if jitter <= 0:
        return float(base_delay)
    low, high = 1.0 - jitter, 1.0 + jitter
    return max(1.0, base_delay * generator.uniform(low, high))


def sending_day_index(sending_days_so_far: int) -> int:
    """Which rung of the warm-up ladder we are on, counting from zero.

    This is a count of days mail actually went out on - not calendar days since
    the first send, which a pause of a week silently converted into "warm-up
    complete".
    """
    return max(0, sending_days_so_far)


@dataclass(frozen=True, slots=True)
class HealthLimits:
    """Thresholds that pause a campaign instead of letting it dig a hole."""

    max_consecutive_failures: int = 5
    max_bounce_rate: float = 0.20
    min_sends_for_bounce_check: int = 10


def should_auto_pause(
    consecutive_failures: int,
    bounced: int,
    contacted: int,
    limits: HealthLimits | None = None,
) -> str:
    """Return a reason to pause, or ``""`` to carry on.

    ``contacted`` is people written to, bounced ones included, and it is the same
    denominator the dashboard and the Stats screen divide by. It used to be
    ``sent`` with the bounces added on here, which made this check read a lower
    rate than the screens for the same hour - the guard was more relaxed than the
    number it was guarding.
    """
    limits = limits or HealthLimits()
    if consecutive_failures >= limits.max_consecutive_failures:
        return f"{consecutive_failures} consecutive send failures"
    if contacted >= limits.min_sends_for_bounce_check:
        rate = bounced / contacted
        if rate > limits.max_bounce_rate:
            return f"bounce rate {rate:.0%} over the last hour ({bounced}/{contacted})"
    return ""
