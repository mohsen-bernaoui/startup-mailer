"""Watching a rate move, rather than comparing it to one line.

The bounce guard holds the list to 5%. That is a decision rule and it is a good
one, but it answers only "are we over?" - and a rate has more to say than that.
Two bounces from ten and twenty from a hundred are both 20%, and the first is
noise while the second is a finding. A fixed line cannot tell them apart because
it never looks at the denominator.

A control chart does. The centre line is the pooled rate, and the limits are
computed **per day from that day's sample**, so a light day gets wide limits and
a heavy day narrow ones. A point outside them is a day that does not belong to
the same process as the others, which is a different and more useful statement
than "above 5%".

Two honest constraints are enforced here rather than papered over:

* The usual 3-sigma limits assume the normal approximation to the binomial, which
  needs roughly ``np ≥ 5``. At fifty sends and a 6% rate that is 3, so this draws
  **exact binomial limits** and marks the days where the sample is too thin for
  either.
* A Shewhart chart needs about 44 subgroups to notice a one-sigma drift. An EWMA
  needs about 10, which is the difference between seeing a list decay and being
  told about it after the fact - so one sits beside the other.

Pure arithmetic over lists, like ``app.sending.policy``, so it tests without a
database.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from itertools import pairwise
from math import sqrt
from statistics import NormalDist

#: Below this the normal approximation to the binomial is not trustworthy, and
#: 3-sigma limits computed from it are decoration rather than statistics.
MIN_EXPECTED_EVENTS = 5

#: Weight on the newest point. 0.2 is the usual choice: enough memory to smooth
#: a quiet day, enough responsiveness to move within a week.
EWMA_LAMBDA = 0.2

#: Limits at this many sigma, matching the Shewhart convention beside it.
SIGMA = 3.0


@dataclass(frozen=True, slots=True)
class Point:
    """One subgroup - here, one day's sending."""

    label: str
    sample: int
    events: int
    rate: float
    upper: float
    lower: float
    #: True when this day's sample is large enough for the limits to mean what
    #: they normally mean.
    trustworthy: bool
    #: Which rule, if any, this point breaks.
    signal: str = ""


def control_chart(
    days: list[tuple[str, int, int]], sigma: float = SIGMA
) -> tuple[list[Point], float]:
    """``(points, centre)`` for ``(label, sample, events)`` subgroups.

    The centre line is the pooled rate ``Σevents / Σsample``, not the mean of the
    daily rates. Averaging rates would give a day of four sends the same vote as
    a day of eighty, which is the mistake this whole module exists to avoid.
    """
    usable = [(label, n, k) for label, n, k in days if n > 0]
    if not usable:
        return ([], 0.0)

    total_sample = sum(n for _, n, _ in usable)
    total_events = sum(k for _, _, k in usable)
    centre = total_events / total_sample

    points: list[Point] = []
    for label, sample, events in usable:
        expected = centre * sample
        trustworthy = expected >= MIN_EXPECTED_EVENTS
        if trustworthy:
            spread = sigma * sqrt(centre * (1 - centre) / sample)
            upper, lower = centre + spread, max(0.0, centre - spread)
        else:
            upper, lower = _binomial_limits(centre, sample)
        points.append(
            Point(
                label=label,
                sample=sample,
                events=events,
                rate=round(events / sample, 6),
                upper=round(upper, 6),
                lower=round(lower, 6),
                trustworthy=trustworthy,
            )
        )

    return (_flag(points, centre), round(centre, 6))


def _binomial_limits(centre: float, sample: int) -> tuple[float, float]:
    """Limits from the binomial itself, for a sample too small to approximate.

    A normal-approximation band on an expected count of three is not a 3-sigma
    band; it is a number with the right shape and the wrong meaning. This walks
    the actual distribution to the points holding the outer 0.135% each side -
    the tail area 3 sigma corresponds to - so the limits stay interpretable
    exactly where the usual formula stops being.
    """
    tail = 1 - NormalDist().cdf(SIGMA)  # ≈ 0.00135
    cumulative = 0.0
    lower_k, upper_k = 0, sample
    probability = (1 - centre) ** sample if centre < 1 else 0.0

    for k in range(sample + 1):
        if k:
            # Recurrence rather than factorials: exact, and it cannot overflow
            # on a sample size this loop might otherwise be asked to handle.
            probability *= (sample - k + 1) / k * centre / (1 - centre)
        cumulative += probability
        if cumulative <= tail:
            lower_k = k + 1
        if cumulative >= 1 - tail:
            upper_k = k
            break

    return (min(1.0, upper_k / sample), max(0.0, lower_k / sample))


#: Nelson's first three rules - the ones that read on a series this short. The
#: rest need fifteen or more points before they can fire at all.
RULE_BEYOND = "a day outside the limits"
RULE_SHIFT = "nine days on one side of the centre"
RULE_TREND = "six days climbing"


def _flag(points: list[Point], centre: float) -> list[Point]:
    """Mark the points that break a run rule.

    The rules catch what a threshold cannot: a run of nine days all slightly
    above the centre never crosses any line, and is a process that has moved.
    """
    flagged = list(points)
    for index, point in enumerate(flagged):
        signal = ""
        if point.rate > point.upper or point.rate < point.lower:
            signal = RULE_BEYOND
        elif index >= 8 and all(p.rate > centre for p in flagged[index - 8:index + 1]):
            signal = RULE_SHIFT
        elif index >= 5:
            window = flagged[index - 5:index + 1]
            if all(b.rate > a.rate for a, b in pairwise(window)):
                signal = RULE_TREND
        if signal:
            # `replace`, not `Point(**point.__dict__, ...)`: these are
            # `slots=True` dataclasses and have no `__dict__` at all.
            flagged[index] = replace(point, signal=signal)
    return flagged


@dataclass(frozen=True, slots=True)
class Drift:
    """One point of the smoothed series."""

    label: str
    value: float
    upper: float
    lower: float
    alarming: bool


def ewma(
    days: list[tuple[str, int, int]], weight: float = EWMA_LAMBDA, sigma: float = SIGMA
) -> list[Drift]:
    """The same days, smoothed, so a slow drift becomes visible.

    ``z_i = λ·rate_i + (1-λ)·z_(i-1)``, starting from the pooled rate. The limits
    use the exact variance for the ``i``-th point::

        Var[z_i] = σ² · (λ/(2-λ)) · (1 - (1-λ)^(2i))

    including the ``(1-(1-λ)^2i)`` term rather than only its steady-state limit,
    because the early points have genuinely less information behind them and
    deserve wider limits. Using the steady-state value from the first day makes
    the chart alarm on day two of every campaign.
    """
    usable = [(label, n, k) for label, n, k in days if n > 0]
    if not usable:
        return []

    centre = sum(k for _, _, k in usable) / sum(n for _, n, _ in usable)
    smoothed = centre
    out: list[Drift] = []

    for index, (label, sample, events) in enumerate(usable, start=1):
        smoothed = weight * (events / sample) + (1 - weight) * smoothed
        variance = (
            centre * (1 - centre) / sample
            * (weight / (2 - weight))
            * (1 - (1 - weight) ** (2 * index))
        )
        spread = sigma * sqrt(max(variance, 0.0))
        upper, lower = centre + spread, max(0.0, centre - spread)
        out.append(
            Drift(
                label=label,
                value=round(smoothed, 6),
                upper=round(upper, 6),
                lower=round(lower, 6),
                alarming=smoothed > upper,
            )
        )
    return out
