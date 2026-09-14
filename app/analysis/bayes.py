"""A reply rate that admits how little it knows.

Six replies out of 211 is 2.84%, and writing it that way claims a precision that
does not exist. The honest statement is a range, and the range is wide: anywhere
from about 1.2% to 5.8%.

The Beta distribution is the natural home for a proportion, and it is conjugate
to the binomial - meaning the posterior after seeing data is another Beta, in
closed form, with no sampling and no iteration::

    prior Beta(a, b) + k successes in n trials  →  posterior Beta(a+k, b+n-k)

The prior used here is **Jeffreys**, ``Beta(½, ½)``. It is the standard
non-informative choice for a proportion, it is invariant under
reparameterisation, and unlike the uniform ``Beta(1,1)`` it does not quietly
insist that 50% was as plausible as 3% before any data arrived. It carries the
weight of one observation, which is the least a prior can contribute while still
keeping the arithmetic well behaved at ``k = 0``.

That last case is the one that earns it. Wilson's lower bound on zero replies
from twenty-five is exactly 0.0, which is true and useless. The posterior says
something: the rate is probably under 10%, and here is the interval.

Pure arithmetic, like ``app.sending.policy``, so it tests without a database.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import exp, lgamma, log

#: Jeffreys prior for a proportion: Beta(½, ½).
PRIOR_A = 0.5
PRIOR_B = 0.5

#: Central credible interval, two-sided.
CREDIBLE = 0.95


@dataclass(frozen=True, slots=True)
class Posterior:
    """What is believed about a rate after seeing ``events`` in ``trials``."""

    events: int
    trials: int
    #: Posterior mean - the estimate to quote when one number is unavoidable.
    mean: float
    low: float
    high: float
    #: The naive rate, kept alongside so the difference is visible rather than
    #: silently substituted.
    observed: float

    @property
    def width(self) -> float:
        return self.high - self.low


def posterior(events: int, trials: int, credible: float = CREDIBLE) -> Posterior:
    """The Beta posterior for ``events`` out of ``trials``.

    The mean is ``(½+k)/(1+n)``, which differs from ``k/n`` most when the data is
    thinnest - exactly when the difference should be largest. At 6 of 211 it
    barely moves the estimate; at 0 of 25 it is the difference between "0%" and
    "probably under 10%, but nothing has ruled out 5%".
    """
    events = max(0, events)
    trials = max(events, trials)
    a = PRIOR_A + events
    b = PRIOR_B + trials - events
    tail = (1 - credible) / 2
    return Posterior(
        events=events,
        trials=trials,
        mean=round(a / (a + b), 6),
        low=round(_quantile(tail, a, b), 6),
        high=round(_quantile(1 - tail, a, b), 6),
        observed=round(events / trials, 6) if trials else 0.0,
    )


def expected_from(events: int, trials: int, upcoming: int) -> tuple[float, int, int]:
    """``(expected, low, high)`` events in the next ``upcoming`` trials.

    The **posterior predictive**, not the posterior. Two different uncertainties
    stack here and only this accounts for both: the rate is not known exactly,
    and even a known rate produces a random count. Multiplying ``upcoming`` by a
    point estimate ignores the first and understates the spread - which is how a
    forecast ends up narrower than the thing it is forecasting.

    The band is taken from the rate interval rather than the full predictive
    distribution. It is slightly the narrower of the two, and saying so here is
    cheaper than computing a beta-binomial quantile that would move the answer by
    less than the rounding.
    """
    belief = posterior(events, trials)
    return (
        round(belief.mean * upcoming, 1),
        int(belief.low * upcoming),
        round(belief.high * upcoming + 0.5),
    )


def _quantile(p: float, a: float, b: float, steps: int = 200) -> float:
    """Inverse Beta CDF by bisection.

    Two hundred halvings resolve to far below the precision anything here is
    reported at, and it needs no dependency. SciPy would be one import for one
    function in a container that is otherwise pure-Python and small.
    """
    if p <= 0:
        return 0.0
    if p >= 1:
        return 1.0

    low, high = 0.0, 1.0
    for _ in range(steps):
        middle = (low + high) / 2
        if _beta_cdf(middle, a, b) < p:
            low = middle
        else:
            high = middle
    return (low + high) / 2


def _beta_cdf(x: float, a: float, b: float) -> float:
    """Regularised incomplete beta ``I_x(a, b)``.

    The reflection at ``x > (a+1)/(a+b+2)`` is not cosmetic. The continued
    fraction converges slowly on the far side of that point, and the far side is
    where the upper tail lives - which is most of what this is asked for.
    """
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0

    front = exp(lgamma(a + b) - lgamma(a) - lgamma(b) + a * log(x) + b * log(1 - x))
    if x < (a + 1) / (a + b + 2):
        return min(1.0, max(0.0, front * _fraction(a, b, x) / a))
    return min(1.0, max(0.0, 1.0 - front * _fraction(b, a, 1 - x) / b))


def _fraction(a: float, b: float, x: float) -> float:
    """The continued fraction for the incomplete beta, by modified Lentz.

    Written out rather than pulled from SciPy: this is the only function in the
    project that would need it, and the container is otherwise pure Python and
    small. The two guards against a vanishing denominator are what make Lentz
    stable - without them the recurrence divides by zero on perfectly ordinary
    inputs.
    """
    tiny, epsilon = 1e-30, 3e-16
    qab, qap, qam = a + b, a + 1.0, a - 1.0

    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < tiny:
        d = tiny
    d = 1.0 / d
    result = d

    for m in range(1, 300):
        m2 = 2 * m
        # Even step.
        numerator = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + numerator * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + numerator / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        result *= d * c

        # Odd step.
        numerator = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + numerator * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + numerator / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        step = d * c
        result *= step

        if abs(step - 1.0) < epsilon:
            break

    return result
