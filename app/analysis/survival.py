"""When replies arrive, from data where most of the answer has not happened yet.

Reply timing is not an average. Of 211 people written to, six have replied and
205 have not replied **so far** - and "so far" is the whole problem. Averaging
the six that came back says nothing about the population. Counting the other 205
as refusals is worse: somebody written to yesterday has had a day to answer and
somebody written to a fortnight ago has had a fortnight, and treating those as
the same observation throws away the difference that matters.

The name for this is right-censoring, and the product-limit estimator is the
standard way to handle it::

    S(t) = Π (1 - dⱼ/nⱼ)   over reply times tⱼ ≤ t

where ``nⱼ`` is how many were still waiting just before ``tⱼ`` and ``dⱼ`` how
many replied at it. Each person contributes to the denominator for exactly as
long as they were genuinely under observation, and then leaves without being
counted as a refusal.

Everything here is pure arithmetic over lists, like ``app.sending.policy``, so it
tests without a database.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import exp, log, sqrt

#: 95%, two-sided.
Z = 1.96


@dataclass(frozen=True, slots=True)
class Step:
    """One point on the curve: a moment at which somebody replied."""

    #: Hours since the message went out.
    hours: float
    #: Still waiting immediately before this moment.
    at_risk: int
    #: Replied at this moment.
    replied: int
    #: Probability of *still waiting* after it - the survival function.
    waiting: float
    #: Probability of having replied by now, which is what a reader wants.
    replied_by: float
    low: float
    high: float


def kaplan_meier(
    observed: list[tuple[float, bool]], z: float = Z
) -> list[Step]:
    """The reply curve for ``(hours, replied)`` observations.

    ``hours`` is time under observation - until the reply for those who answered,
    until now for those who have not. ``replied`` is False for the second group,
    and those are the censored ones: they leave the risk set without an event.

    Confidence bands use the **log-log** transform rather than the plain normal
    one. At these sample sizes the plain interval routinely runs past 0 or 1,
    and a band claiming a probability of 1.08 discredits the whole chart.
    Greenwood supplies the variance::

        Var[S(t)] = S(t)² Σ dⱼ / (nⱼ(nⱼ - dⱼ))

    Returns one step per *reply* moment. Censored observations shape the curve
    through the risk set without adding steps of their own, which is exactly the
    behaviour that makes them worth keeping.
    """
    if not observed:
        return []

    # Ties matter: two replies at the same hour is one step with d=2, not two
    # steps of d=1, and treating them separately biases the estimate downward.
    moments = sorted({hours for hours, replied in observed if replied})
    total = len(observed)
    steps: list[Step] = []
    surviving = 1.0
    greenwood = 0.0

    for moment in moments:
        at_risk = sum(1 for hours, _ in observed if hours >= moment)
        replied = sum(1 for hours, event in observed if event and hours == moment)
        if at_risk <= 0:
            continue

        surviving *= 1 - replied / at_risk
        if at_risk > replied:
            greenwood += replied / (at_risk * (at_risk - replied))

        low, high = _log_log_band(surviving, greenwood, z)
        steps.append(
            Step(
                hours=moment,
                at_risk=at_risk,
                replied=replied,
                waiting=round(surviving, 6),
                replied_by=round(1 - surviving, 6),
                # Reported as "replied by", so the band flips with it: the upper
                # bound on having replied is the lower bound on still waiting.
                low=round(1 - high, 6),
                high=round(1 - low, 6),
            )
        )

    assert total  # the list was non-empty, so at least one person was observed
    return steps


def _log_log_band(surviving: float, greenwood: float, z: float) -> tuple[float, float]:
    """Pointwise band for S(t), kept inside [0, 1] by construction.

    The plain interval - the estimate plus or minus z standard errors - is
    symmetric and unbounded, which is wrong at both ends of a probability.
    Transforming to ``log(-log S)`` puts the arithmetic on a scale where the
    normal approximation behaves, then maps back: the band comes out asymmetric,
    tighter where the estimate is confident, and unable to escape the unit
    interval however small the sample.
    """
    if surviving <= 0 or surviving >= 1 or greenwood <= 0:
        return (max(0.0, surviving), min(1.0, surviving))

    # The standard deviation of log(-log S), from Greenwood by the delta method.
    spread = sqrt(greenwood) / abs(log(surviving))
    factor = exp(z * spread)
    return (surviving ** factor, surviving ** (1 / factor))


def replied_by(steps: list[Step], hours: float) -> float:
    """Share expected to have replied within ``hours``, read off the curve."""
    answer = 0.0
    for step in steps:
        if step.hours > hours:
            break
        answer = step.replied_by
    return answer


def median_wait(steps: list[Step]) -> float | None:
    """Hours by which half of those who will reply have replied.

    ``None`` when the curve never reaches half, which is the usual case early
    on and is the honest answer rather than extrapolating to one. Reported this
    way for the reason the estimator exists: a median read off a curve that
    stops at 40% is a number invented by the reader.
    """
    for step in steps:
        if step.replied_by >= 0.5:
            return step.hours
    return None


def still_to_come(steps: list[Step], waiting: list[float]) -> tuple[float, float, float]:
    """``(expected, low, high)`` further replies from people already written to.

    The question the curve exists to answer. Somebody contacted two hours ago
    still sits almost entirely in front of the curve; somebody contacted three
    weeks ago is behind nearly all of it. For each, the chance of a reply still
    to come is the share of the curve their elapsed time has not yet covered::

        P(reply | nothing yet after h) = (plateau - replied_by(h)) / (1 - replied_by(h))

    Summing those is the expected count. The band comes from the widest and
    narrowest the curve allows, which is wide on six events and honest about it.

    ``plateau`` is the curve's final value, not 1.0: most people never reply at
    all, and assuming everyone eventually does would turn a 3% reply rate into a
    promise of 211.
    """
    if not steps or not waiting:
        return (0.0, 0.0, 0.0)

    plateau = steps[-1].replied_by
    plateau_low = steps[-1].low
    plateau_high = steps[-1].high

    def remaining(ceiling: float) -> float:
        total = 0.0
        for hours in waiting:
            so_far = replied_by(steps, hours)
            if so_far >= 1.0:
                continue
            left = (ceiling - so_far) / (1 - so_far)
            total += max(0.0, left)
        return total

    return (
        round(remaining(plateau), 2),
        round(remaining(plateau_low), 2),
        round(remaining(plateau_high), 2),
    )
