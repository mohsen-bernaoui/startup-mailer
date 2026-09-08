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
from math import sqrt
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
    """Thresholds that pause a campaign instead of letting it dig a hole.

    Two bounce numbers, because they answer different questions.
    ``max_bounce_rate`` reads the **last hour** and catches a bad batch within
    minutes - it is a spike detector and is deliberately loose, since one bounce
    in ten sends is 10% and means nothing. ``sustained_bounce_rate`` reads a week
    and catches a list that is quietly poor, which is the thing that actually
    reflects on the account and which nothing here used to measure at all.

    On the 5%: it is a **widely used industry line, not a Gmail rule.** Google's
    sender guidelines publish one threshold - spam complaints below 0.3% - and no
    bounce figure whatsoever. Worse, that 0.3% is unmeasurable from a consumer
    account, because Postmaster Tools needs a domain you control. So the guard
    here is a proxy chosen against industry consensus, and saying so is the
    difference between a considered default and an invented authority.

    ``warn_bounce_rate`` is the same consensus read as a band rather than a line:
    under 3% is healthy, 3-5% is worth looking at, over 5% is doing damage. It
    only reports, and exists so the first news is not the campaign stopping.
    """

    max_consecutive_failures: int = 5
    #: The last hour. A spike.
    max_bounce_rate: float = 0.20
    min_sends_for_bounce_check: int = 10
    #: A week. The rate the account is judged on.
    sustained_bounce_rate: float = 0.05
    min_sends_for_sustained_check: int = 100
    #: Reported, never acted on.
    warn_bounce_rate: float = 0.03


def wilson_lower_bound(successes: int, trials: int, z: float = 1.96) -> float:
    """The low end of a 95% Wilson interval on ``successes / trials``.

    Used instead of the observed rate wherever a decision is made about a *kind*
    of address, because the observed rate on a small sample is mostly noise: 4
    bounces from 25 reads as 16%, and the honest statement is "somewhere between
    6% and 34%".

    Wilson rather than the textbook normal interval because the normal one is
    badly wrong exactly here - small samples and proportions near zero, where it
    happily returns negative lower bounds.

    Taking the *lower* bound is what makes a threshold self-correcting for sample
    size: a small sample needs a far worse observed rate to clear it, a large one
    needs only a little, and no arbitrary "enough data" constant has to be chosen
    to make that true.
    """
    if trials <= 0:
        return 0.0
    proportion = successes / trials
    denominator = 1 + z * z / trials
    centre = (proportion + z * z / (2 * trials)) / denominator
    spread = (z / denominator) * sqrt(
        proportion * (1 - proportion) / trials + z * z / (4 * trials * trials)
    )
    return max(0.0, centre - spread)


def should_auto_pause(
    consecutive_failures: int,
    bounced: int,
    contacted: int,
    limits: HealthLimits | None = None,
    *,
    sustained: tuple[int, int] | None = None,
) -> str:
    """Return a reason to pause, or ``""`` to carry on.

    ``contacted`` is people written to, bounced ones included, and it is the same
    denominator the dashboard and the Stats screen divide by. It used to be
    ``sent`` with the bounces added on here, which made this check read a lower
    rate than the screens for the same hour - the guard was more relaxed than the
    number it was guarding.

    ``sustained`` is the same pair over a week. The reason names which window
    fired, because "bounce rate 6%" means two very different things depending on
    whether it describes the last hour or the last seven days, and the person
    reading it on a phone cannot tell them apart otherwise.
    """
    limits = limits or HealthLimits()
    if consecutive_failures >= limits.max_consecutive_failures:
        return f"{consecutive_failures} consecutive send failures"

    if contacted >= limits.min_sends_for_bounce_check:
        rate = bounced / contacted
        if rate > limits.max_bounce_rate:
            return f"bounce rate {rate:.0%} over the last hour ({bounced}/{contacted})"

    if sustained is not None:
        weekly_bounced, weekly_contacted = sustained
        if weekly_contacted >= limits.min_sends_for_sustained_check:
            rate = weekly_bounced / weekly_contacted
            if rate > limits.sustained_bounce_rate:
                return (
                    f"bounce rate {rate:.1%} over the last 7 days "
                    f"({weekly_bounced}/{weekly_contacted}) - above the "
                    f"{limits.sustained_bounce_rate:.0%} the list is held to"
                )
    return ""


def bounce_warning(bounced: int, contacted: int, limits: HealthLimits | None = None) -> str:
    """A word about the sustained rate before it becomes a pause, or ``""``.

    Separate from :func:`should_auto_pause` on purpose: this one never stops
    anything. By the time the 5% guard fires you are already past where the
    industry benchmarks put "look into this", and the first news of a degrading
    list should not be the campaign halting.
    """
    limits = limits or HealthLimits()
    if contacted < limits.min_sends_for_sustained_check:
        return ""
    rate = bounced / contacted
    if rate > limits.sustained_bounce_rate:
        return ""  # past warning; `should_auto_pause` owns this
    if rate > limits.warn_bounce_rate:
        return (
            f"bounce rate {rate:.1%} over the last 7 days ({bounced}/{contacted}) - "
            f"healthy is under {limits.warn_bounce_rate:.0%}, and sending pauses at "
            f"{limits.sustained_bounce_rate:.0%}"
        )
    return ""
