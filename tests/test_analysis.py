"""The maths behind the Stats models, checked against worked examples.

Every number here is one I can compute by hand, because that is the only way to
test a statistical function honestly: asserting that a formula returns what the
same formula returned last week proves nothing. Where a textbook example exists
it is used verbatim.

The properties matter as much as the values. A survival curve must never rise, a
credible interval must contain its own mean, control limits must widen on a small
sample. Those hold for every input, and they are what catches a rewrite that
keeps the tests passing by accident.
"""

from __future__ import annotations

import pytest

from app.analysis import bayes, spc, survival


class TestTheReplyCurve:
    """Kaplan-Meier, on data where most of the answer has not happened yet.

    Of everyone written to, a handful replied and the rest have not replied *so
    far* - and "so far" differs per person. Somebody contacted yesterday has had
    a day; somebody contacted a fortnight ago has had a fortnight. Averaging the
    repliers ignores the rest; counting the rest as refusals pretends those two
    observations are the same.
    """

    def test_the_textbook_example(self) -> None:
        """Six observations, two censored, worked by hand.

        Events at 1 and 4 hours; censored at 2, 3 and 5.

            t=1: 6 at risk, 1 replied -> S = 1 - 1/6        = 0.8333
            t=4: 3 at risk, 1 replied -> S = 0.8333 * 2/3   = 0.5556

        The censored observations never appear as steps. They shape the curve by
        shrinking the risk set - at t=4 only three of the six remain - which is
        the entire mechanism.
        """
        observed = [(1.0, True), (2.0, False), (3.0, False),
                    (4.0, True), (5.0, False), (6.0, False)]
        steps = survival.kaplan_meier(observed)

        assert [s.hours for s in steps] == [1.0, 4.0]
        assert steps[0].waiting == pytest.approx(0.8333, abs=0.0005)
        assert steps[1].waiting == pytest.approx(0.5556, abs=0.0005)
        assert steps[1].at_risk == 3, "the censored observations left the risk set"

    def test_ties_are_one_step_not_two(self) -> None:
        """Two replies at the same hour is d=2 at one moment. Treated as two
        separate steps the risk set is wrong for the second and the estimate
        drifts low."""
        both = survival.kaplan_meier([(1.0, True), (1.0, True), (2.0, False), (3.0, False)])
        assert len(both) == 1
        assert both[0].replied == 2
        assert both[0].waiting == pytest.approx(0.5)

    def test_with_nothing_censored_it_is_just_the_proportion(self) -> None:
        """The reduction that says the estimator is not doing anything exotic:
        with complete observation it is the plain fraction."""
        steps = survival.kaplan_meier([(1.0, True), (2.0, True), (3.0, True), (4.0, True)])
        assert steps[-1].replied_by == pytest.approx(1.0)
        assert steps[0].replied_by == pytest.approx(0.25)

    def test_the_curve_never_goes_backwards(self) -> None:
        """A share that has replied cannot fall. Guards any rewrite of the
        product loop."""
        observed = [(float(i), i % 3 == 0) for i in range(1, 30)]
        replied = [s.replied_by for s in survival.kaplan_meier(observed)]
        assert replied == sorted(replied)

    def test_the_band_stays_inside_zero_and_one(self) -> None:
        """Why the log-log transform is used. The plain interval - estimate plus
        or minus z standard errors - is symmetric and unbounded, and on a handful
        of events it routinely reports a probability above 1, which discredits
        the whole chart."""
        for observed in ([(1.0, True), (2.0, False)],
                         [(1.0, True), (1.0, True), (2.0, True)],
                         [(float(i), i == 1) for i in range(1, 50)]):
            for step in survival.kaplan_meier(observed):
                assert 0.0 <= step.low <= step.replied_by <= step.high <= 1.0

    def test_no_replies_means_no_curve(self) -> None:
        assert survival.kaplan_meier([(1.0, False), (2.0, False)]) == []
        assert survival.kaplan_meier([]) == []

    def test_the_median_is_none_until_the_curve_reaches_half(self) -> None:
        """A median read off a curve that stops at 40% is invented by the reader.
        Early on this is the usual case, and `None` is the honest answer."""
        shallow = survival.kaplan_meier([(1.0, True)] + [(2.0, False)] * 20)
        assert survival.median_wait(shallow) is None

        deep = survival.kaplan_meier([(1.0, True), (2.0, True), (3.0, True), (4.0, False)])
        assert survival.median_wait(deep) == 2.0


class TestHowManyRepliesAreStillOwed:
    """The number the curve exists to produce: of everyone already written to,
    how many are still inside the window where replies arrive."""

    def _curve(self):  # type: ignore[no-untyped-def]
        # Replies at 1h and 10h out of twenty; the rest observed to 100h.
        return survival.kaplan_meier(
            [(1.0, True), (10.0, True)] + [(100.0, False)] * 18
        )

    def test_somebody_contacted_moments_ago_still_has_it_all_ahead(self) -> None:
        expected, _, _ = survival.still_to_come(self._curve(), [0.0])
        plateau = self._curve()[-1].replied_by
        assert expected == pytest.approx(plateau, abs=0.01)

    def test_somebody_contacted_long_ago_has_almost_none_left(self) -> None:
        expected, _, _ = survival.still_to_come(self._curve(), [500.0])
        assert expected < 0.01

    def test_it_never_promises_more_than_the_curve_plateaus_at(self) -> None:
        """The mistake this guards against: assuming everyone eventually replies.
        Most never do, and a curve that plateaus at 10% must not turn two hundred
        waiting recipients into two hundred expected replies."""
        curve = self._curve()
        expected, _, _ = survival.still_to_come(curve, [0.0] * 200)
        assert expected == pytest.approx(200 * curve[-1].replied_by, rel=0.01)
        assert expected < 200

    def test_the_band_brackets_the_estimate(self) -> None:
        expected, low, high = survival.still_to_come(self._curve(), [0.0] * 50)
        assert low <= expected <= high

    def test_nothing_waiting_means_nothing_owed(self) -> None:
        assert survival.still_to_come(self._curve(), []) == (0.0, 0.0, 0.0)


class TestTheControlChart:
    """A rate compared against its own history, not against a fixed line.

    Two bounces from ten and twenty from a hundred are both 20%. A threshold
    cannot tell them apart because it never looks at the denominator; limits
    computed per subgroup can.
    """

    def test_the_centre_is_pooled_not_averaged(self) -> None:
        """Averaging daily rates gives a day of four sends the same vote as a day
        of eighty. Here: pooled is 11/104, the mean of the rates is 27%."""
        points, centre = spc.control_chart([("light", 4, 1), ("heavy", 100, 10)])
        assert centre == pytest.approx(11 / 104, abs=0.0005)
        assert len(points) == 2

    def test_a_small_sample_gets_wider_limits(self) -> None:
        """The whole point. The same rate on ten sends and on a thousand is not
        the same evidence, and the limits are what says so."""
        points, _ = spc.control_chart([("small", 10, 1), ("big", 1000, 100)] * 3)
        small = next(p for p in points if p.label == "small")
        big = next(p for p in points if p.label == "big")
        assert (small.upper - small.lower) > (big.upper - big.lower)

    def test_a_thin_day_is_marked_rather_than_pretended(self) -> None:
        """`np >= 5` is the validity rule for the normal approximation. At fifty
        sends and a 6% rate that is 3, so this project's real days fail it - and
        drawing a 3-sigma band there would be a number with the right shape and
        the wrong meaning."""
        points, _ = spc.control_chart([("day", 50, 3), ("day2", 50, 3)])
        assert all(not p.trustworthy for p in points)

        plenty, _ = spc.control_chart([("day", 500, 30), ("day2", 500, 30)])
        assert all(p.trustworthy for p in plenty)

    def test_exact_limits_still_bracket_the_centre(self) -> None:
        points, centre = spc.control_chart([("thin", 20, 1)] * 4)
        for point in points:
            assert point.lower <= centre <= point.upper
            assert point.lower >= 0.0 and point.upper <= 1.0

    def test_a_day_outside_the_limits_is_flagged(self) -> None:
        days = [(f"d{i}", 200, 10) for i in range(8)] + [("spike", 200, 60)]
        points, _ = spc.control_chart(days)
        assert points[-1].signal == spc.RULE_BEYOND

    def test_a_run_on_one_side_is_flagged_without_crossing_anything(self) -> None:
        """The pattern a threshold can never see: nine days each slightly above
        the centre, none of them over any line, and the process has moved."""
        days = [(f"low{i}", 400, 20) for i in range(9)]
        days += [(f"high{i}", 400, 28) for i in range(9)]
        points, _ = spc.control_chart(days)
        assert any(p.signal == spc.RULE_SHIFT for p in points)

    def test_a_climb_is_flagged(self) -> None:
        days = [(f"d{i}", 400, 10 + i * 6) for i in range(7)]
        points, _ = spc.control_chart(days)
        assert any(p.signal == spc.RULE_TREND for p in points)

    def test_a_steady_process_is_not_flagged(self) -> None:
        """The false-alarm side. A guard that cries wolf on a healthy list is
        worse than no guard, because it trains you to ignore it."""
        points, _ = spc.control_chart([(f"d{i}", 400, 20) for i in range(15)])
        assert not any(p.signal for p in points)

    def test_empty_input_is_not_an_error(self) -> None:
        assert spc.control_chart([]) == ([], 0.0)
        assert spc.control_chart([("empty", 0, 0)]) == ([], 0.0)


class TestTheDriftChart:
    """EWMA: about ten subgroups to notice a one-sigma drift, against roughly
    forty-four for a Shewhart chart. That gap is the difference between seeing a
    list decay and being told about it afterwards."""

    def test_it_smooths_a_single_bad_day(self) -> None:
        """One spike should move the line a little, not all the way - otherwise
        it is the daily chart with extra steps."""
        steady = [(f"d{i}", 100, 5) for i in range(10)]
        drift = spc.ewma([*steady, ("spike", 100, 40)])
        assert drift[-1].value < 0.40
        assert drift[-1].value > drift[-2].value

    def test_a_sustained_shift_eventually_alarms(self) -> None:
        days = [(f"d{i}", 200, 10) for i in range(10)]
        days += [(f"bad{i}", 200, 40) for i in range(10)]
        drift = spc.ewma(days)
        assert any(d.alarming for d in drift), "a doubled rate held for ten days went unnoticed"

    def test_a_steady_rate_never_alarms(self) -> None:
        assert not any(d.alarming for d in spc.ewma([(f"d{i}", 200, 10) for i in range(20)]))

    def test_early_points_get_wider_limits(self) -> None:
        """The `(1-(1-λ)^2i)` term. Using the steady-state variance from the
        first day makes the chart alarm on day two of every campaign."""
        drift = spc.ewma([(f"d{i}", 200, 10) for i in range(12)])
        assert (drift[0].upper - drift[0].lower) < (drift[-1].upper - drift[-1].lower)

    def test_empty_input_is_not_an_error(self) -> None:
        assert spc.ewma([]) == []


class TestTheRateAsABelief:
    """Six replies from 211 is 2.84%, and writing it that way claims a precision
    that is not there."""

    def test_the_posterior_mean_is_the_jeffreys_update(self) -> None:
        belief = bayes.posterior(6, 211)
        assert belief.mean == pytest.approx((0.5 + 6) / (1 + 211), abs=1e-6)
        assert belief.observed == pytest.approx(6 / 211, abs=1e-6)

    def test_the_interval_contains_the_mean_and_is_wide_when_it_should_be(self) -> None:
        belief = bayes.posterior(6, 211)
        assert belief.low < belief.mean < belief.high
        assert 0.005 < belief.low < 0.02
        assert 0.04 < belief.high < 0.07

    def test_zero_events_still_says_something(self) -> None:
        """The case that earns the prior. Wilson's lower bound on 0 of 25 is
        exactly 0.0 - true and useless. The posterior rules out the high rates
        while declining to claim the true rate is zero."""
        belief = bayes.posterior(0, 25)
        assert belief.observed == 0.0
        assert belief.mean > 0.0
        assert belief.high < 0.15, "0 of 25 does not rule out 5%, but it does rule out 15%"

    def test_more_data_narrows_it(self) -> None:
        thin = bayes.posterior(3, 100)
        thick = bayes.posterior(30, 1000)
        assert thick.width < thin.width

    @pytest.mark.parametrize(("x", "a", "b", "expected"), [
        # Beta(1,1) is uniform, so its CDF is the identity.
        (0.25, 1, 1, 0.25),
        (0.90, 1, 1, 0.90),
        # Beta(3,1) has density 3x², so the CDF is x³.
        (0.50, 3, 1, 0.125),
        (0.20, 3, 1, 0.008),
        # Beta(1,3): 1-(1-x)³.
        (0.50, 1, 3, 0.875),
        # Beta(2,3) at a half: 11/16, by integrating 12x(1-x)².
        (0.50, 2, 3, 0.6875),
    ])
    def test_the_cdf_matches_its_closed_forms(
        self, x: float, a: float, b: float, expected: float
    ) -> None:
        """Every case here can be integrated by hand, which is the only way to
        test a continued fraction honestly - asserting it returns what it
        returned last week proves nothing about whether it is right.

        The first attempt at this failed all of them: the Lentz recurrence was
        written with the reflection and the normalising constant tangled
        together, and it agreed with itself perfectly while being wrong.
        """
        assert bayes._beta_cdf(x, a, b) == pytest.approx(expected, abs=1e-9)

    @pytest.mark.parametrize("a", [0.5, 1, 2, 5, 20])
    def test_a_symmetric_beta_has_its_median_at_a_half(self, a: float) -> None:
        """Beta(a,a) is symmetric about 0.5 for every a. Independent of the
        closed forms above, and it exercises the reflection branch."""
        assert bayes._quantile(0.5, a, a) == pytest.approx(0.5, abs=1e-6)

    def test_the_quantile_inverts_the_cdf(self) -> None:
        for p in (0.025, 0.5, 0.975):
            x = bayes._quantile(p, 3.5, 40.5)
            assert bayes._beta_cdf(x, 3.5, 40.5) == pytest.approx(p, abs=1e-4)


class TestWhatTheNextSendsShouldProduce:
    def test_it_scales_with_the_posterior_not_the_raw_rate(self) -> None:
        expected, low, high = bayes.expected_from(6, 211, 500)
        belief = bayes.posterior(6, 211)
        assert expected == pytest.approx(belief.mean * 500, abs=0.5)
        assert low < expected < high

    def test_the_band_is_wider_on_thinner_evidence(self) -> None:
        """Two campaigns at the same observed rate, one with ten times the
        evidence. A point estimate cannot tell them apart; this must."""
        _, thin_low, thin_high = bayes.expected_from(3, 100, 1000)
        _, thick_low, thick_high = bayes.expected_from(30, 1000, 1000)
        assert (thin_high - thin_low) > (thick_high - thick_low)

    def test_nothing_upcoming_is_nothing_expected(self) -> None:
        assert bayes.expected_from(6, 211, 0) == (0.0, 0, 0)
