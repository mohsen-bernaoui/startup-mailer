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
from typing import Any, NamedTuple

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
    #: The line a campaign has to come back *under* before sending restarts by
    #: itself - deliberately below the one that stops it.
    #:
    #: One threshold did both jobs, which is a thermostat with no deadband: a
    #: campaign at 5.01% pauses, one clean send dilutes it to 4.99%, it resumes,
    #: the next bounce puts it back over, and it pauses again. Every cycle of
    #: that spends real delivery attempts on a list already known to be bad.
    #: Two points of gap means coming back needs the rate to actually improve
    #: rather than to wobble.
    resume_bounce_rate: float = 0.03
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
    return _wilson(successes, trials, z)[0]


def wilson_upper_bound(successes: int, trials: int, z: float = 1.96) -> float:
    """The high end of the same interval.

    Shown, never acted on. The screens report a projected bounce rate that
    decides whether sending restarts by itself, and a bare percentage hides how
    much of it is sampling noise: 6 bounces from 121 is 4.96%, and the honest
    statement is "somewhere between 2.3% and 10.4%".

    Deliberately not a gate. Requiring the *upper* bound to clear the threshold
    before resuming would read as the rigorous choice and is in fact an
    impossible one: a paused campaign sends nothing, so its sample can only
    shrink, and a shrinking sample widens this bound. The condition could then
    only be met by the sending it forbids. See the resume gate in
    ``app.maintenance``.
    """
    return _wilson(successes, trials, z)[1]


def _wilson(successes: int, trials: int, z: float) -> tuple[float, float]:
    if trials <= 0:
        return 0.0, 1.0
    proportion = successes / trials
    denominator = 1 + z * z / trials
    centre = (proportion + z * z / (2 * trials)) / denominator
    spread = (z / denominator) * sqrt(
        proportion * (1 - proportion) / trials + z * z / (4 * trials * trials)
    )
    return max(0.0, centre - spread), min(1.0, centre + spread)


#: The lift a comparison here has any hope of resolving.
#:
#: Not a preference - arithmetic. Detecting a 50%% improvement on a 3% reply rate
#: needs roughly 5,200 messages per variant, which is over 200 sending days at
#: fifty a day. A doubling needs about 1,400, which is about eight weeks. Below
#: that, the honest report is "no verdict yet", and this is the lift the estimate
#: below is quoted against.
DETECTABLE_LIFT = 1.0

#: Sends a day, for turning a sample into a wait. Read from the schedule where
#: one exists; this is the fallback so the arithmetic never divides by nothing.
ASSUMED_DAILY_SENDS = 50


def sample_for_lift(baseline: float, lift: float = DETECTABLE_LIFT) -> int:
    """The **fewest** messages per variant that could call a ``lift`` improvement.

    The textbook two-proportion sample size at 95% confidence and 80% power,
    written out rather than looked up so the number on the screen and the number
    in the reasoning cannot drift apart.

    A floor, and labelled one wherever it is shown. Published tables - including
    the one this was checked against - run roughly double for the same inputs,
    because they carry more conservative assumptions than they state. Where the
    two disagree the honest report is "no sooner than this", since the failure
    that matters here is believing a question is settled when it is not. The
    direction of the error is disclosed rather than tuned away with a constant
    nobody could derive.

    It exists because the variant panel was quietly reporting noise. "5 sent, 1
    replied, 20.0%" is not a result, and the product spent a week teaching the
    *kind* table to say so while the *variant* table went on implying winners
    from single-digit samples.
    """
    if baseline <= 0 or baseline >= 1 or lift <= 0:
        return 0
    treated = min(baseline * (1 + lift), 0.999)
    gap = treated - baseline
    if gap <= 0:
        return 0
    # z(0.975) = 1.96 for significance, z(0.80) = 0.84 for power.
    pooled = (baseline + treated) / 2
    numerator = (1.96 * sqrt(2 * pooled * (1 - pooled)) + 0.84 * sqrt(
        baseline * (1 - baseline) + treated * (1 - treated)
    )) ** 2
    return int(numerator / (gap * gap)) + 1


def verdict_distance(
    replied: int, sent: int, *, daily: int = ASSUMED_DAILY_SENDS, baseline: float = 0.0
) -> dict[str, Any]:
    """How far this comparison is from being able to say anything.

    ``baseline`` defaults to the observed rate, which is the right reference when
    there is nothing better; a caller that knows the campaign's overall rate
    should pass it, since a variant's own rate on twenty sends is not a baseline.

    Reported rather than hidden because the answer is often "not from here". At
    fifty sends a day a small copy change is not a testable question, and knowing
    that is worth more than a percentage that looks like an answer.
    """
    rate = baseline or (replied / sent if sent else 0.0)
    needed = sample_for_lift(rate or 0.03)
    remaining = max(0, needed - sent)
    return {
        "low": round(wilson_lower_bound(replied, sent), 4),
        "high": round(wilson_upper_bound(replied, sent), 4),
        "sample_needed": needed,
        "sends_remaining": remaining,
        "days_remaining": (remaining + daily - 1) // daily if daily > 0 else 0,
        "decided": sent >= needed,
    }


#: What the sustained check makes of a (bounced, contacted) pair.
#:
#: Three answers, not two, and the third is the one that matters. Under the
#: sample floor the guard *abstains* - it neither blocks nor approves - and
#: collapsing that into "not blocking" is how a campaign gets released because
#: its evidence expired rather than because its list improved. On a real
#: corpus that is not hypothetical: a week out from a pause the window can read
#: 7.2% on 83 people, worse than the rate that stopped it, and still not block.
BLOCKS, CLEAR, NO_SAMPLE = "blocks", "clear", "no_sample"


def guard_state(
    bounced: int,
    contacted: int,
    limits: HealthLimits | None = None,
    *,
    threshold: float | None = None,
) -> str:
    """``blocks``, ``clear`` or ``no_sample`` for one sustained-window reading.

    One definition, called from two places: the forecast classifies each
    projected day with it, and the auto-resume gate asks it about right now. The
    screen promising a date the worker will not act on is precisely what two
    copies of this comparison would produce - the same reason ``_kind_expr``
    lives beside ``_kind_rank``.

    ``threshold`` overrides the line only, never the sample floor, so
    :func:`resume_state` is this same comparison read against a stricter number
    rather than a second implementation of it.
    """
    limits = limits or HealthLimits()
    if contacted < limits.min_sends_for_sustained_check:
        return NO_SAMPLE
    line = limits.sustained_bounce_rate if threshold is None else threshold
    return BLOCKS if bounced / contacted > line else CLEAR


def resume_state(bounced: int, contacted: int, limits: HealthLimits | None = None) -> str:
    """The same reading judged against the line for *starting again*.

    ``clear`` here means the campaign may restart on its own; ``blocks`` means
    the rate is good enough not to have paused it but not good enough to release
    it, which is the whole point of having two numbers.

    **The point estimate, not a Wilson bound - measured, not assumed.** The
    statistically tidy version of "release needs evidence" is to require the
    Wilson *upper* bound under the resume line, and at this account's volume that
    is a gate that can never open. A paused campaign sends nothing, so its
    seven-day window drains rather than grows, and the bound gets *worse* as it
    waits:

    ``14 Sep 6/103 hi 12.1%  ->  15 Sep 2/118 hi 6.0%  ->  21 Sep 1/55 hi 9.6%``

    The best it reaches across the whole horizon is 5.4%, and then the sample
    collapses to nothing on the 22nd. Requiring under 3% would have been a
    permanent refusal wearing a statistic's clothes - and a guard that can only
    ever say no is worse than no guard, because it looks like it works.

    The sample floor is what carries "enough evidence" here, and it already
    does: below ``min_sends_for_sustained_check`` this abstains rather than
    releasing, so a window that has emptied out cannot be mistaken for a window
    that came back clean.
    """
    limits = limits or HealthLimits()
    return guard_state(bounced, contacted, limits, threshold=limits.resume_bounce_rate)


#: Which check stopped a campaign. Recorded in the pause payload, because the
#: only other way to recover it later is to parse the sentence back out of prose
#: - and something does need it later: auto-resume must never clear a pause it
#: did not cause, and it decides from this rather than from wording.
CHECK_FAILURES, CHECK_HOURLY, CHECK_SUSTAINED = "failures", "hourly", "sustained"


class PauseVerdict(NamedTuple):
    """A reason to pause and the check that produced it.

    Falsy when nothing fired, so ``if should_auto_pause(...)`` still reads the
    way it did when this returned a bare string.
    """

    reason: str = ""
    check: str = ""

    def __bool__(self) -> bool:
        return bool(self.reason)


#: Refusals this far into recent bounces mean the account is the problem.
#:
#: A share rather than a count, because one policy rejection out of forty is a
#: fussy server and a third of them is a pattern. Paired with a floor, because
#: one refusal out of one is not a trend.
BLOCKED_SHARE_LIMIT = 0.30
MIN_BOUNCES_FOR_REPUTATION = 5

#: What the reputation check found. Named separately from the pause checks so a
#: reader can tell "the account is refused" from "this list is bad".
CHECK_REFUSED = "refused"


def reputation_verdict(
    consecutive_failures: int,
    blocked: int,
    bounced: int,
    limits: HealthLimits | None = None,
) -> PauseVerdict:
    """Is the **account** in trouble - as opposed to this particular list?

    Two questions live in this module and conflating them breaks one of them.
    :func:`should_auto_pause` asks whether a list is bad, and its answer is to
    pause the campaign sending it; that is right, because addresses that do not
    exist are a property of the list. This asks whether the sender is being
    refused, and its answer is to stop everything, because a refused sender is
    refused on every path.

    The distinction is not pedantry, it is what keeps the guards from
    deadlocking. Follow-ups go to addresses that accepted a message a week ago,
    so they are both low-risk and the cheapest way to bring a sustained bounce
    rate back under its line. Gate them on list quality and the rate can never
    recover: nothing is allowed to send, so nothing dilutes, and the list stays
    above the line for ever, held there by the guard. Gate them on refusals and
    nothing is frozen.

    ``consecutive_failures`` belongs here rather than beside the bounce rates for
    the same reason: an SMTP connection that keeps failing is a fact about this
    account, not about who is being written to.
    """
    limits = limits or HealthLimits()
    if consecutive_failures >= limits.max_consecutive_failures:
        return PauseVerdict(
            f"{consecutive_failures} consecutive send failures", CHECK_REFUSED
        )
    if bounced >= MIN_BOUNCES_FOR_REPUTATION and blocked / bounced > BLOCKED_SHARE_LIMIT:
        return PauseVerdict(
            f"{blocked} of the last {bounced} bounces were refused as policy "
            f"({blocked / bounced:.0%}) - that is the account being blocked, not "
            "the list being wrong",
            CHECK_REFUSED,
        )
    return PauseVerdict()


def should_auto_pause(
    consecutive_failures: int,
    bounced: int,
    contacted: int,
    limits: HealthLimits | None = None,
    *,
    sustained: tuple[int, int] | None = None,
) -> PauseVerdict:
    """Return a reason to pause and which check found it, or an empty verdict.

    ``contacted`` is people written to, bounced ones included, and it is the same
    denominator the dashboard and the Stats screen divide by. It used to be
    ``sent`` with the bounces added on here, which made this check read a lower
    rate than the screens for the same hour - the guard was more relaxed than the
    number it was guarding.

    ``sustained`` is the same pair over a week. The reason names which window
    fired, because "bounce rate 6%" means two very different things depending on
    whether it describes the last hour or the last seven days, and the person
    reading it on a phone cannot tell them apart otherwise.

    ``check`` says the same thing in a form a machine can act on. The sentences
    below are unchanged to the byte: they are stored on ``campaign.last_error``,
    quoted in the alert and shown in the status strip, and a rewording here would
    silently change all three.
    """
    limits = limits or HealthLimits()
    if consecutive_failures >= limits.max_consecutive_failures:
        return PauseVerdict(
            f"{consecutive_failures} consecutive send failures", CHECK_FAILURES
        )

    if contacted >= limits.min_sends_for_bounce_check:
        rate = bounced / contacted
        if rate > limits.max_bounce_rate:
            return PauseVerdict(
                f"bounce rate {rate:.0%} over the last hour ({bounced}/{contacted})",
                CHECK_HOURLY,
            )

    if sustained is not None:
        weekly_bounced, weekly_contacted = sustained
        if guard_state(weekly_bounced, weekly_contacted, limits) == BLOCKS:
            rate = weekly_bounced / weekly_contacted
            return PauseVerdict(
                f"bounce rate {rate:.1%} over the last 7 days "
                f"({weekly_bounced}/{weekly_contacted}) - above the "
                f"{limits.sustained_bounce_rate:.0%} the list is held to",
                CHECK_SUSTAINED,
            )
    return PauseVerdict()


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
