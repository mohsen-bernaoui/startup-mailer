"""Knowing which addresses are worth writing to, and stopping before the account is.

The product had one bounce instrument: the rate over the last hour, pausing at
20%. That is a spike detector and it is good at that. Nothing measured the
sustained rate - the one a mailbox provider actually judges - so a list running
at a steady 8% would have gone to the end of the queue without a word.

It also measured every kind of address as one number. `rh@`, a guessed
`firstname.lastname@` and `contact@` are three different bets, and on the corpus
that prompted this they behaved very differently:

    hr-role     61 contacted   3.3% bounced   6.6% replied
    named       75 contacted   5.3% bounced   1.3% replied
    catch-all   25 contacted  16.0% bounced   0.0% replied

The catch-all row is the reason for every restraint in here. It looks damning and
it is 25 sends: 0 replies from 25 cannot tell "never replies" from "replies at
5%", and its bounce rate could honestly be anywhere from 6% to 34%.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from itertools import pairwise

import pytest

from app.campaigns.selection import (
    KIND_CATCH_ALL,
    KIND_HR,
    KIND_NAMED,
    MIN_KIND_SAMPLE,
    _kind_rank,
    _spread,
    address_kind,
)
from app.sending.policy import (
    BLOCKS,
    CHECK_FAILURES,
    CHECK_HOURLY,
    CHECK_REFUSED,
    CHECK_SUSTAINED,
    CLEAR,
    NO_SAMPLE,
    HealthLimits,
    bounce_warning,
    guard_state,
    reputation_verdict,
    resume_state,
    sample_for_lift,
    should_auto_pause,
    verdict_distance,
    wilson_lower_bound,
    wilson_upper_bound,
)


class TestTheConfidenceBound:
    """The observed rate on a small sample is mostly noise, and the whole point
    of the per-kind gate is to not act on it."""

    @pytest.mark.parametrize(("bounced", "sent", "expected"), [
        (4, 25, 0.0640),    # catch-all today: 16% observed
        (10, 60, 0.0931),   # the same rate, at the sample the gate waits for
        (4, 75, 0.0209),    # named: 5.3% observed
        (2, 61, 0.0090),    # hr: 3.3% observed
    ])
    def test_the_bounds_are_the_ones_this_was_designed_against(
        self, bounced: int, sent: int, expected: float
    ) -> None:
        """Pinned so a change to the maths cannot pass quietly - every threshold
        in this file was chosen by reading these four numbers."""
        assert wilson_lower_bound(bounced, sent) == pytest.approx(expected, abs=0.0005)

    def test_a_small_sample_must_be_far_worse_to_clear_the_line(self) -> None:
        """This is what makes the gate self-correcting: 16% on 25 sends barely
        clears 5%, while the same 16% on 100 sends clears it comfortably."""
        limits = HealthLimits()
        assert wilson_lower_bound(4, 25) > limits.sustained_bounce_rate
        assert wilson_lower_bound(16, 100) > wilson_lower_bound(4, 25)

    def test_a_mildly_worse_rate_is_not_condemned(self) -> None:
        """At a true 8% the bound does not clear 5% until several hundred sends.
        That restraint is the point: a kind that is a little worse should not be
        stopped on a hunch."""
        limits = HealthLimits()
        assert wilson_lower_bound(8, 100) < limits.sustained_bounce_rate
        assert wilson_lower_bound(16, 200) < limits.sustained_bounce_rate

    def test_nothing_is_ever_negative(self) -> None:
        """The textbook normal interval returns negative lower bounds near zero,
        which is why this uses Wilson."""
        assert wilson_lower_bound(0, 10) == 0.0
        assert wilson_lower_bound(0, 0) == 0.0

    def test_the_upper_bound_is_the_other_end_of_the_same_interval(self) -> None:
        """Shown on the forecast so a projected rate carries its uncertainty
        instead of reading as a measurement. 6 of 121 is 4.96%, and the honest
        statement is 2.3% to 10.4%."""
        assert wilson_lower_bound(6, 121) == pytest.approx(0.0229, abs=0.0005)
        assert wilson_upper_bound(6, 121) == pytest.approx(0.1040, abs=0.0005)
        assert wilson_upper_bound(0, 0) == 1.0

    def test_the_interval_widens_as_the_sample_shrinks(self) -> None:
        """The property that makes an upper-bound resume gate impossible rather
        than merely strict: a paused campaign sends nothing, so its sample can
        only shrink, and the bound it would have to clear only moves away."""
        wide = wilson_upper_bound(6, 121) - wilson_lower_bound(6, 121)
        narrow = wilson_upper_bound(30, 605) - wilson_lower_bound(30, 605)
        assert wide > narrow, "the same rate on five times the sample is not tighter"
        assert wilson_upper_bound(6, 83) > wilson_upper_bound(6, 121)


class TestTheTwoGuards:
    """Two windows, two questions, and a reason that says which fired - "bounce
    rate 6%" means very different things about an hour and about a week."""

    def test_the_hourly_guard_still_catches_a_spike(self) -> None:
        verdict = should_auto_pause(0, 6, 20)
        assert "last hour" in verdict.reason and "30%" in verdict.reason
        assert verdict.check == CHECK_HOURLY

    def test_the_sustained_guard_catches_a_slow_drift(self) -> None:
        """The case that used to run to the end of the queue unremarked: never
        bad enough in any single hour, steadily bad over a week."""
        assert not should_auto_pause(0, 0, 0)
        verdict = should_auto_pause(0, 0, 0, sustained=(30, 400))
        assert "7 days" in verdict.reason and "7.5%" in verdict.reason
        assert verdict.check == CHECK_SUSTAINED

    def test_a_healthy_week_says_nothing(self) -> None:
        assert not should_auto_pause(0, 0, 0, sustained=(8, 400))

    def test_neither_fires_below_its_sample(self) -> None:
        """Four bounces from twenty-five must not pause anything, in either
        window. It is the number that started this and it is not evidence."""
        assert not should_auto_pause(0, 4, 25, sustained=(4, 25))

    def test_consecutive_failures_still_win(self) -> None:
        verdict = should_auto_pause(5, 0, 0)
        assert "consecutive" in verdict.reason
        assert verdict.check == CHECK_FAILURES

    def test_the_reason_names_the_window(self) -> None:
        """On a phone, a pause reason is all you get."""
        hourly = should_auto_pause(0, 6, 20).reason
        weekly = should_auto_pause(0, 0, 0, sustained=(30, 400)).reason
        assert "hour" in hourly and "hour" not in weekly
        assert "7 days" in weekly

    def test_an_empty_verdict_is_falsy(self) -> None:
        """`if should_auto_pause(...)` has to keep reading the way it did when
        this returned a bare string, or every call site becomes a place to get
        the polarity wrong."""
        assert not should_auto_pause(0, 0, 0)
        assert should_auto_pause(5, 0, 0)

    def test_the_sentences_are_unchanged(self) -> None:
        """These three strings are stored on `campaign.last_error`, quoted in the
        pause alert and shown in the status strip. Reporting *which* check fired
        was added beside them, not instead of them, and a reworded sentence here
        would change all three places silently."""
        assert should_auto_pause(5, 0, 0).reason == "5 consecutive send failures"
        assert should_auto_pause(0, 6, 20).reason == (
            "bounce rate 30% over the last hour (6/20)"
        )
        assert should_auto_pause(0, 0, 0, sustained=(10, 159)).reason == (
            "bounce rate 6.3% over the last 7 days (10/159) - above the 5% "
            "the list is held to"
        )


class TestWhatTheGuardMakesOfAReading:
    """Three answers, not two. The third is the one that matters: under the
    sample floor the guard *abstains*, and reading that as "not blocking" is how
    a campaign gets released because its evidence expired rather than because
    its list improved."""

    def test_over_the_line_on_a_real_sample_blocks(self) -> None:
        assert guard_state(10, 159) == BLOCKS

    def test_under_the_line_on_a_real_sample_is_clear(self) -> None:
        assert guard_state(6, 121) == CLEAR

    def test_a_thin_sample_abstains_however_bad_it_looks(self) -> None:
        """7.2% on 83 people - worse than the rate that stopped the campaign,
        and still not a verdict. This is the shape the window takes a week after
        a pause, once the sends that made it have aged out."""
        assert guard_state(6, 83) == NO_SAMPLE
        assert guard_state(6, 83) != BLOCKS
        assert guard_state(6, 83) != CLEAR

    def test_it_is_the_predicate_the_pause_uses(self) -> None:
        """The forecast and the resume gate both ask this. If it disagreed with
        `should_auto_pause`, the screen would promise a date the worker would
        not act on."""
        for bounced, contacted in [(10, 159), (6, 121), (6, 83), (0, 0), (30, 400)]:
            paused = bool(should_auto_pause(0, 0, 0, sustained=(bounced, contacted)))
            assert paused == (guard_state(bounced, contacted) == BLOCKS)


class TestTheDeadband:
    """Two lines, not one. A campaign stops above 5% and starts again only below
    3%, and the gap between them is what stops it oscillating: with a single
    threshold, 5.01% pauses, one clean send dilutes it to 4.99%, it resumes, the
    next bounce puts it over, and every lap spends a delivery attempt on a list
    already known to be bad."""

    def test_the_resume_line_sits_below_the_pause_line(self) -> None:
        """Not a detail. At or above, it is the old single-threshold behaviour
        wearing two names."""
        limits = HealthLimits()
        assert limits.resume_bounce_rate < limits.sustained_bounce_rate

    def test_the_gap_is_where_a_campaign_stays_paused(self) -> None:
        """4% is the whole point: not bad enough to have stopped it, not good
        enough to start it."""
        assert guard_state(40, 1000) == CLEAR
        assert resume_state(40, 1000) == BLOCKS

    def test_both_ends_agree_outside_the_gap(self) -> None:
        for bounced, contacted in [(20, 1000), (10, 1000), (0, 1000)]:
            assert guard_state(bounced, contacted) == CLEAR
            assert resume_state(bounced, contacted) == CLEAR
        for bounced, contacted in [(60, 1000), (100, 1000)]:
            assert guard_state(bounced, contacted) == BLOCKS
            assert resume_state(bounced, contacted) == BLOCKS

    def test_it_keeps_the_sample_floor_rather_than_its_own(self) -> None:
        """The floor answers "is there evidence"; the line answers "is it good".
        Collapsing them would let a drained window read as a clean one."""
        assert resume_state(0, 99) == NO_SAMPLE
        assert resume_state(0, 100) == CLEAR

    def test_a_wilson_upper_bound_would_never_have_opened(self) -> None:
        """Why release is judged on the point estimate, recorded as arithmetic
        rather than as a comment.

        The tidy version of "release needs evidence" is to require the Wilson
        upper bound under the resume line. A paused campaign sends nothing, so
        its window drains instead of growing, and the bound gets *worse* as it
        waits - it is a gate that can only ever say no.
        """
        # The live sustained window for campaign 9 across its pause, and the
        # best reading in the whole forecast horizon before the sample empties.
        for bounced, contacted in [(6, 103), (2, 118), (1, 101), (1, 55)]:
            assert wilson_upper_bound(bounced, contacted) > HealthLimits().resume_bounce_rate
        # Even a flawless week at this volume fails it, which is the giveaway:
        # the bound is reporting the sample size, not the list.
        assert wilson_upper_bound(0, 117) > HealthLimits().resume_bounce_rate


class TestTheWarningTier:
    """By the time the 5% guard fires you are past where the benchmarks put
    "look at this". The first news should not be the campaign stopping."""

    def test_it_warns_in_the_band_between(self) -> None:
        warning = bounce_warning(16, 400)   # 4%
        assert warning and "4.0%" in warning

    def test_it_says_nothing_when_healthy(self) -> None:
        assert bounce_warning(8, 400) == ""     # 2%

    def test_it_leaves_the_pause_to_the_guard(self) -> None:
        """Above the pause line this stays quiet rather than duplicating the
        message the pause already sends."""
        assert bounce_warning(40, 400) == ""    # 10%, the guard's business

    def test_it_never_pauses(self) -> None:
        """Different function, different job. Asserted because a warning that
        can stop a campaign is not a warning."""
        assert not should_auto_pause(0, 0, 0, sustained=(16, 400))
        assert bounce_warning(16, 400) != ""

    def test_it_needs_a_sample_too(self) -> None:
        assert bounce_warning(4, 25) == ""


class TestWhatKindAnAddressIs:
    @pytest.mark.parametrize(("local", "kind"), [
        ("rh", KIND_HR), ("recrutement", KIND_HR), ("jobs", KIND_HR),
        ("contact", KIND_CATCH_ALL), ("info", KIND_CATCH_ALL),
        ("ahmed.h", KIND_NAMED), ("sarah", KIND_NAMED), ("payroll", KIND_NAMED),
    ])
    def test_the_three_categories(self, local: str, kind: str) -> None:
        assert address_kind(local) == kind

    def test_the_rank_is_derived_from_the_kind(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """One definition. Three copies of "is this a catch-all" is how two
        screens start disagreeing about the same address."""
        from app.db.models import Recipient

        for local, expected in (("rh", 0), ("ahmed.h", 1), ("contact", 2)):
            recipient = Recipient(
                email=f"{local}@x.tn", domain="x.tn", local_part=local,
                quality="clean", status="new",
            )
            assert _kind_rank(recipient) == expected

    def test_the_sql_and_python_versions_agree(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """A classification that disagrees with itself would mis-sort and
        mis-measure in the same breath."""
        from sqlalchemy import select

        from app.campaigns.selection import _kind_expr
        from app.db.models import Recipient

        with app_db.session_scope() as session:
            for local in ("rh", "jobs", "ahmed.h", "contact", "info", "zz"):
                session.add(Recipient(
                    email=f"{local}@x.tn", domain="x.tn", local_part=local,
                    quality="clean", status="new",
                ))
            session.flush()
            rows = session.execute(select(Recipient.local_part, _kind_expr())).all()

        assert rows, "nothing to compare"
        for local, sql_kind in rows:
            assert sql_kind == address_kind(local), f"{local}: SQL and Python disagree"


class TestTheWorstKindIsSpreadNotPiled:
    """Sorting strictly by kind puts the best first, which sounds right and
    produces the wrong shape: catch-alls are a third of the queue, so they arrive
    as one block at the end and those days run at their own bounce rate - which
    would trip the sustained guard that exists to catch exactly that."""

    def _recipients(self, app_db, locals_: list[str]):  # type: ignore[no-untyped-def]
        from app.db.models import Recipient

        made = []
        with app_db.session_scope() as session:
            for index, local in enumerate(locals_):
                recipient = Recipient(
                    email=f"{local}{index}@x{index}.tn", domain=f"x{index}.tn",
                    local_part=local, quality="clean", status="new",
                )
                session.add(recipient)
                made.append(recipient)
            session.flush()
            session.expunge_all()
        return made

    def test_no_two_catch_alls_land_together(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The guarantee that is actually achievable. A fixed "one in four"
        cannot hold when catch-alls are a third of the list, and the first
        version of this pretended otherwise by dumping the remainder at the end -
        recreating the block it was written to remove."""
        people = self._recipients(app_db, ["contact"] * 8 + ["ahmed.h"] * 16)
        order = [address_kind(r.local_part) for r in _spread(people)]

        for first, second in pairwise(order):
            assert not (first == KIND_CATCH_ALL and second == KIND_CATCH_ALL), (
                f"two catch-alls in a row: {order}"
            )

    def test_the_tail_carries_no_more_than_its_share(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The specific failure this replaces: five dealt in, three appended, and
        the last four sends of the campaign were three catch-alls.

        Asserted as a *share* rather than a fixed count, because at eight in
        twenty-four the honest density is one in three - demanding fewer than
        that anywhere would be asking for arithmetic that does not exist."""
        people = self._recipients(app_db, ["contact"] * 8 + ["ahmed.h"] * 16)
        order = [address_kind(r.local_part) for r in _spread(people)]

        tail = order[-6:]
        fair = len(tail) * order.count(KIND_CATCH_ALL) / len(order)
        assert tail.count(KIND_CATCH_ALL) <= fair + 1, f"a pile at the end: {tail}"

    def test_they_are_spread_across_the_whole_run(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Both halves should carry roughly their share, which is what stops a
        day of sending being all of one kind."""
        people = self._recipients(app_db, ["contact"] * 8 + ["ahmed.h"] * 16)
        order = [address_kind(r.local_part) for r in _spread(people)]
        half = len(order) // 2
        assert order[:half].count(KIND_CATCH_ALL) >= 3
        assert order[half:].count(KIND_CATCH_ALL) >= 3

    def test_hr_roles_still_lead(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """They are the best on both bounce rate and reply rate, and nothing
        here changes that."""
        people = self._recipients(app_db, ["contact", "ahmed.h", "rh", "info", "sarah"])
        order = [address_kind(r.local_part) for r in _spread(people)]
        assert order[0] == KIND_HR

    def test_nothing_is_lost(self, app_db) -> None:  # type: ignore[no-untyped-def]
        people = self._recipients(app_db, ["contact"] * 5 + ["rh"] * 3 + ["ahmed.h"] * 7)
        assert len(_spread(people)) == len(people)
        assert {r.email for r in _spread(people)} == {r.email for r in people}

    def test_one_kind_alone_is_left_as_it_is(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """With nothing to interleave against, there is no shape to fix."""
        people = self._recipients(app_db, ["contact"] * 4)
        assert len(_spread(people)) == 4


class TestTheEvidenceGate:
    """The one subtraction the product makes on its own evidence."""

    def _sent(self, session, kind_local: str, count: int, bounced: int) -> None:  # type: ignore[no-untyped-def]
        from app.db.models import Recipient, Send, SendStatus, Template

        template = session.query(Template).filter(Template.name == "en_initial").one()
        for index in range(count):
            is_bounce = index < bounced
            recipient = Recipient(
                email=f"{kind_local}{index}@d{index}.tn", domain=f"d{index}.tn",
                local_part=kind_local, quality="clean",
                status="bounced" if is_bounce else "sent",
            )
            session.add(recipient)
            session.flush()
            session.add(Send(
                recipient_id=recipient.id, template_id=template.id, step=0,
                status=SendStatus.BOUNCED.value if is_bounce else SendStatus.SENT.value,
            ))
        session.flush()

    def test_it_does_nothing_at_twenty_five_sends(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Wilson alone would have stopped catch-alls on day one - its bound at
        4/25 is 6.4%, already over the line. The sample floor is a fairness rule:
        a category judged on a quarter of a trial has not had a trial."""
        from app.campaigns.selection import stopped_kinds

        with app_db.session_scope() as session:
            self._sent(session, "contact", 25, 4)
            assert stopped_kinds(session) == {}

    def test_it_stops_a_kind_once_the_sample_is_real(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.campaigns.selection import stopped_kinds

        with app_db.session_scope() as session:
            self._sent(session, "contact", MIN_KIND_SAMPLE, 10)
            stopped = stopped_kinds(session)

        assert KIND_CATCH_ALL in stopped
        assert "16%" in stopped[KIND_CATCH_ALL] or "17%" in stopped[KIND_CATCH_ALL]
        assert "allowing for the sample size" in stopped[KIND_CATCH_ALL]

    def test_a_good_kind_is_never_stopped(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.campaigns.selection import stopped_kinds

        with app_db.session_scope() as session:
            self._sent(session, "rh", 100, 3)
            assert stopped_kinds(session) == {}

    def test_a_borderline_kind_is_left_alone(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """8% observed on 100 sends has a floor of 4.1% - under the line, so it
        keeps going. Stopping it would be acting on the observed rate, which is
        the mistake this replaces."""
        from app.campaigns.selection import stopped_kinds

        with app_db.session_scope() as session:
            self._sent(session, "named.person", 100, 8)
            assert stopped_kinds(session) == {}

    def test_a_list_bad_everywhere_stops_nothing(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Every kind over the line used to empty every queue for good."""
        from app.campaigns.selection import stopped_kinds

        with app_db.session_scope() as session:
            for local in ("contact", "rh", "named.person"):
                self._sent(session, local, MIN_KIND_SAMPLE, 10)
            assert stopped_kinds(session) == {}

    def test_the_selection_reports_what_it_held_back(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """A gate that silently removed a third of a queue would be
        indistinguishable from a bug."""
        from app.campaigns import service
        from app.campaigns.selection import resolve_selection
        from app.db.models import SelectionMode, Source, Template

        with app_db.session_scope() as session:
            self._sent(session, "contact", MIN_KIND_SAMPLE, 10)
            session.add(Source(filename="f.pdf", sha256="x", kind="pdf"))
            template = session.query(Template).filter(Template.name == "en_initial").one()
            campaign = service.create_campaign(session, "gated", template.id)
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_FILTER, {"quality": ["clean"]}
            )
            _, summary = resolve_selection(session, campaign, per_domain_cap=5)

        assert summary.stopped_kinds, "the reason is not reported"
        assert "catch-all" in summary.stopped_kinds[0]


class TestMeasuringEachKind:
    def test_the_three_kinds_are_always_present(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Including at zero. A kind missing from the table reads as "no data"
        when it means "never sent", and those need different decisions."""
        from app.db.repositories import outcomes_by_kind

        with app_db.session_scope() as session:
            rows = outcomes_by_kind(session)
        assert [r["kind"] for r in rows] == [KIND_HR, KIND_NAMED, KIND_CATCH_ALL]

    def test_it_reports_both_rates_and_the_sample(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """A bounce rate without its denominator is what invites acting on four
        bounces out of twenty-five."""
        from app.db.repositories import outcomes_by_kind

        with app_db.session_scope() as session:
            TestTheEvidenceGate()._sent(session, "contact", 25, 4)
            row = next(r for r in outcomes_by_kind(session) if r["kind"] == KIND_CATCH_ALL)

        assert row["contacted"] == 25 and row["bounced"] == 4
        assert row["bounce_rate"] == pytest.approx(0.16)
        assert row["bounce_floor"] == pytest.approx(0.0640, abs=0.0005)

    def test_it_narrows_with_the_filters(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """`send_filters` exists so the next statistic added here is correct by
        default; one that ignored them would put a picture of everything above a
        table of one campaign."""
        from app.campaigns import service
        from app.db.models import Send, Template
        from app.db.repositories import outcomes_by_kind

        with app_db.session_scope() as session:
            TestTheEvidenceGate()._sent(session, "contact", 10, 2)
            template = session.query(Template).filter(Template.name == "en_initial").one()
            mine = service.create_campaign(session, "mine", template.id)
            session.flush()
            # Attribute half the sends to a campaign, leave the rest unattached.
            for send in session.query(Send).limit(4):
                send.campaign_id = mine.id
            session.flush()

            everything = outcomes_by_kind(session)
            scoped = outcomes_by_kind(session, campaign_id=mine.id)

        assert sum(r["contacted"] for r in everything) == 10
        assert sum(r["contacted"] for r in scoped) == 4, "the campaign filter was ignored"


class TestWhenTheBlockLifts:
    """A pause says sending stopped. Nothing said when it ends - and the answer
    is not a date: the seven-day window is a rolling timestamp, so the block
    lifts partway through a day and can close again the same morning."""

    def _aged(self, session, days_ago: float, count: int, bounced: int) -> None:  # type: ignore[no-untyped-def]
        """``count`` people contacted ``days_ago`` days ago, ``bounced`` of them
        bouncing. Dated explicitly, because every question here is about when a
        send falls out of the window."""
        from app.db.models import Recipient, Send, SendStatus, Template

        when = datetime.now() - timedelta(days=days_ago)
        template = session.query(Template).filter(Template.name == "en_initial").one()
        tag = str(days_ago).replace(".", "x")
        for index in range(count):
            is_bounce = index < bounced
            recipient = Recipient(
                email=f"rh{tag}n{index}@d{tag}n{index}.tn",
                domain=f"d{tag}n{index}.tn", local_part="rh", quality="clean",
                status="bounced" if is_bounce else "sent",
            )
            session.add(recipient)
            session.flush()
            session.add(Send(
                recipient_id=recipient.id, template_id=template.id, step=0,
                sent_at=when,
                status=SendStatus.BOUNCED.value if is_bounce else SendStatus.SENT.value,
            ))
        session.flush()

    def test_it_reads_exactly_what_the_guard_reads(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The assertion that stops the screen and the worker drifting apart.
        This computes the same rule a second way - per person rather than per
        query - so the two agreeing is the requirement, not a given."""
        from app.db.repositories import bounce_forecast, recent_bounce_rate

        with app_db.session_scope() as session:
            self._aged(session, 1.0, 120, 9)
            self._aged(session, 6.0, 40, 3)
            forecast = bounce_forecast(session)
            assert (forecast["bounced"], forecast["contacted"]) == recent_bounce_rate(
                session, days=7
            )

    def test_every_ages_out_equals_the_delta_above_it(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """`ages_out` exists to answer "what is falling out", so a wrong answer
        there is worse than no column. It is a measured delta, never an
        attribution to a calendar day - a day's sends straddle two rows whenever
        the reading instant falls inside the sending window."""
        from app.db.repositories import bounce_forecast

        with app_db.session_scope() as session:
            for days_ago, count, bounced in [(6.5, 30, 1), (5.5, 40, 4), (3.0, 50, 2)]:
                self._aged(session, days_ago, count, bounced)
            rows = bounce_forecast(session)["days"]

        assert rows[0]["ages_out"] is None, "the first row has nothing above it"
        for above, row in pairwise(rows):
            assert row["ages_out"]["people"] == above["contacted"] - row["contacted"]
            assert row["ages_out"]["bounced"] == above["bounced"] - row["bounced"]

        assert sum(r["ages_out"]["people"] for r in rows[1:]) == (
            rows[0]["contacted"] - rows[-1]["contacted"])
        assert sum(r["ages_out"]["bounced"] for r in rows[1:]) == (
            rows[0]["bounced"] - rows[-1]["bounced"])

    def test_a_thin_window_is_not_reported_as_clear(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The shape a week after a pause: the rate reads *worse* than the one
        that stopped the campaign, and the guard still does not block, because
        the sends that proved it have aged out. Rendering that as "clear" would
        say the list improved when the only thing that happened is that the
        evidence expired."""
        from app.db.repositories import bounce_forecast

        with app_db.session_scope() as session:
            self._aged(session, 1.0, 83, 6)  # 7.2% on too small a sample
            rows = bounce_forecast(session)["days"]

        assert rows[0]["rate"] > 0.05, "this row is worse than the pause line"
        assert rows[0]["state"] == NO_SAMPLE
        assert rows[0]["state"] != CLEAR

    def test_it_finds_the_moment_not_the_date(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """A block that lifts at 09:10 has not lifted at 09:00, and a date cannot
        say that. Read the same forecast morning and evening and a day-granular
        answer flips."""
        from app.db.repositories import bounce_forecast

        with app_db.session_scope() as session:
            self._aged(session, 6.5, 60, 20)   # leaves in half a day, and is why it blocks
            self._aged(session, 1.0, 130, 0)   # stays, clean, and keeps the sample
            forecast = bounce_forecast(session)

        assert forecast["blocking_now"] is True
        clears = datetime.fromisoformat(forecast["clears_at"])
        assert datetime.now() < clears < datetime.now() + timedelta(days=1)
        assert (clears.hour, clears.minute) != (0, 0), "that is a date, not a moment"

    def test_the_crossing_is_read_just_after_the_boundary(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The window keeps a send while `sent_at >= since`, so at exactly
        `sent_at + 7 days` it is still inside - the boundary is the last instant
        it counts, not the first it does not. Reading *on* the boundary counted
        the very rows that were leaving and put this crossing six days late."""
        from app.db.repositories import bounce_forecast

        with app_db.session_scope() as session:
            self._aged(session, 6.5, 60, 20)
            self._aged(session, 1.0, 130, 0)
            forecast = bounce_forecast(session)

        clears = datetime.fromisoformat(forecast["clears_at"])
        # The bad batch is 6.5 days old, so it leaves in half a day - not in six.
        assert clears < datetime.now() + timedelta(hours=13), (
            f"clears at {clears}, which is the boundary being read on rather than after"
        )

    def test_running_out_of_evidence_is_not_clearing(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """A block that ends only because the sample fell under the floor has not
        lifted - the guard abstained. `clears_at` means the rate came back, which
        is the one thing that justifies sending again, and this fixture goes
        straight from blocking to abstaining without ever passing through it."""
        from app.db.repositories import bounce_forecast

        with app_db.session_scope() as session:
            self._aged(session, 6.5, 60, 8)   # the whole sample leaves at once
            self._aged(session, 1.0, 60, 0)   # too few left behind to judge
            forecast = bounce_forecast(session)

        assert forecast["blocking_now"] is True
        assert forecast["clears_at"] is None, "abstaining was reported as clearing"

    def test_the_clear_spell_is_bounded(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The finding that set the resume job's interval. Aging out drops clean
        sends as readily as bounces, so once a quiet day leaves, the denominator
        shrinks faster than the numerator and the rate climbs back over the line.
        The opening is therefore bounded, and how long it lasts depends entirely
        on how the sends are spread - which is why the job polls in minutes and
        why the forecast reports both ends rather than only the start."""
        from app.db.repositories import bounce_forecast

        with app_db.session_scope() as session:
            self._aged(session, 6.9, 40, 7)
            self._aged(session, 6.6, 80, 0)
            self._aged(session, 0.5, 60, 4)
            forecast = bounce_forecast(session)

        assert forecast["clears_at"], "it never clears, so there is nothing to check"
        if forecast["clear_until"] is not None:
            assert forecast["clear_until"] > forecast["clears_at"]

    def test_the_margin_is_measured_at_the_crossing(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Not at whatever the daily row happens to read. The rows sample once a
        day and the crossing does not wait for them - taking the margin off a row
        reported "no margin" on live data whose block genuinely lifts."""
        from app.db.repositories import bounce_forecast

        with app_db.session_scope() as session:
            self._aged(session, 6.5, 40, 6)
            self._aged(session, 1.0, 120, 5)
            forecast = bounce_forecast(session)

        if forecast["clears_at"]:
            margin = forecast["margin"]
            assert margin is not None, "it clears, so it has a margin"
            assert margin["rate"] <= 0.05
            assert margin["contacted"] >= 100
            assert margin["rate"] == pytest.approx(
                margin["bounced"] / margin["contacted"], abs=0.0001)

    def test_a_healthy_list_has_nothing_to_forecast(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.repositories import bounce_forecast

        with app_db.session_scope() as session:
            self._aged(session, 1.0, 200, 2)
            forecast = bounce_forecast(session)

        assert forecast["blocking_now"] is False
        assert forecast["clears_at"] is None, "nothing is blocked, so nothing clears"


class TestHowFarAVerdictIs:
    """The variant panel was reporting noise as a result.

    "5 sent, 1 replied, 20.0%" is not a finding, and the product spent a week
    teaching the *kind* table to say so while the *variant* table went on
    implying winners from single-digit samples. These numbers are the honest
    answer to "can this question be settled from here?" - and often it is no.
    """

    @pytest.mark.parametrize(("baseline", "expected"), [
        (0.03, 748),    # the reply rate this product actually runs at
        (0.05, 434),
        (0.10, 199),
    ])
    def test_the_arithmetic_is_pinned(self, baseline: float, expected: int) -> None:
        """The textbook two-proportion size at 95% confidence and 80% power,
        derived rather than looked up, so a change to the maths cannot pass
        quietly."""
        assert sample_for_lift(baseline, 1.0) == pytest.approx(expected, abs=2)

    def test_it_is_a_floor_and_the_published_tables_are_higher(self) -> None:
        """`ab-testing/references/sample-size-guide.md` puts a doubling on a 3%
        baseline at 1,400 per variant; the derivation gives 748. The tables carry
        assumptions they do not state, and rather than tune a constant nobody
        could derive, this reports the smaller number and calls it a minimum -
        the direction of the error is then visible instead of hidden.

        The conclusion that matters survives either number: at fifty sends a day
        both are months away, so a small copy change is not a testable question
        here."""
        floor = sample_for_lift(0.03, 1.0)
        assert floor < 1400, "this is the optimistic end and must be labelled so"
        assert floor / 50 > 14, "still weeks away at fifty a day, on the kind figure"

    def test_a_smaller_lift_costs_far_more(self) -> None:
        """Why small copy tweaks are not testable here. Halving the lift you want
        to detect roughly quadruples the sample."""
        doubling = sample_for_lift(0.03, 1.0)
        half = sample_for_lift(0.03, 0.5)
        assert half > 3 * doubling

    def test_it_reports_the_wait_not_only_the_sample(self) -> None:
        """A sample size is abstract; "about eight weeks from here" is the thing
        that decides whether to bother."""
        verdict = verdict_distance(1, 5, daily=50, baseline=0.03)
        assert verdict["decided"] is False
        assert verdict["sends_remaining"] == verdict["sample_needed"] - 5
        assert verdict["days_remaining"] == -(-verdict["sends_remaining"] // 50)

    def test_it_carries_the_interval_so_a_rate_is_never_bare(self) -> None:
        """1 of 5 is 20%, and is also anywhere from 1% to 62%."""
        verdict = verdict_distance(1, 5)
        assert verdict["low"] < 0.05 and verdict["high"] > 0.5

    def test_a_finished_comparison_says_so(self) -> None:
        with_enough = verdict_distance(60, 2000, baseline=0.03)
        assert with_enough["decided"] is True
        assert with_enough["days_remaining"] == 0

    def test_nothing_sent_does_not_divide_by_zero(self) -> None:
        verdict = verdict_distance(0, 0)
        assert verdict["decided"] is False
        assert verdict["sample_needed"] > 0


class TestTwoQuestionsNotOne:
    """"Is this list bad?" and "is this account refused?" are different, and
    merging them breaks one of them.

    The bounce guard lived on the campaign path only. The follow-up path runs
    first in `_tick`, returns early, and never reaches it - so follow-ups sent
    with no guard at all. The obvious repair is to apply the sustained bounce
    rate to both paths, and it is a trap.
    """

    def test_a_bad_list_never_freezes_the_follow_ups(self) -> None:
        """The deadlock, stated as a test.

        Follow-ups go to addresses that accepted a message a week ago. They
        rarely fail, which makes them the cheapest way to add contacted
        recipients and pull a sustained rate back under its line. Gate them on
        that rate and nothing may send, so nothing dilutes, and the list stays
        above the line for ever - held there by the guard that exists to protect
        it.

        This is the assertion that should stop a future reader tidying the two
        guards into one.
        """
        # A week badly over the line, entirely addresses that do not exist.
        assert should_auto_pause(0, 0, 0, sustained=(30, 400)), "the list guard should fire"
        assert not reputation_verdict(0, blocked=0, bounced=30), (
            "a list of guesses halted the messages that were already landing"
        )

    def test_a_refused_account_stops_everything(self) -> None:
        """The other half. A sender being refused is refused on every path, so
        this one is allowed to halt the follow-ups."""
        verdict = reputation_verdict(0, blocked=20, bounced=30)
        assert verdict
        assert verdict.check == CHECK_REFUSED
        assert "blocked" in verdict.reason

    def test_one_fussy_server_is_not_a_pattern(self) -> None:
        """A share with a floor under it. One policy rejection out of one would
        otherwise halt all sending on a single strict recipient."""
        assert not reputation_verdict(0, blocked=1, bounced=1)
        assert not reputation_verdict(0, blocked=1, bounced=4)

    def test_smtp_failing_repeatedly_is_about_the_account(self) -> None:
        """Consecutive failures moved here rather than staying beside the bounce
        rates: a connection that keeps failing is a fact about this account, not
        about who is being written to."""
        assert reputation_verdict(5, blocked=0, bounced=0).check == CHECK_REFUSED

    def test_the_reasons_read_as_different_problems(self) -> None:
        """Both land on `campaign.last_error` and in an alert read on a phone.
        If they sounded alike the distinction would be lost exactly where it
        needs to be clearest."""
        listy = should_auto_pause(0, 0, 0, sustained=(30, 400)).reason
        refused = reputation_verdict(0, blocked=20, bounced=30).reason
        assert "bounce rate" in listy and "the list is held to" in listy
        assert "the account being blocked, not" in refused
