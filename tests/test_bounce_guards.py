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
    HealthLimits,
    bounce_warning,
    should_auto_pause,
    wilson_lower_bound,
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


class TestTheTwoGuards:
    """Two windows, two questions, and a reason that says which fired - "bounce
    rate 6%" means very different things about an hour and about a week."""

    def test_the_hourly_guard_still_catches_a_spike(self) -> None:
        reason = should_auto_pause(0, 6, 20)
        assert "last hour" in reason and "30%" in reason

    def test_the_sustained_guard_catches_a_slow_drift(self) -> None:
        """The case that used to run to the end of the queue unremarked: never
        bad enough in any single hour, steadily bad over a week."""
        assert should_auto_pause(0, 0, 0) == ""
        reason = should_auto_pause(0, 0, 0, sustained=(30, 400))
        assert "7 days" in reason and "7.5%" in reason

    def test_a_healthy_week_says_nothing(self) -> None:
        assert should_auto_pause(0, 0, 0, sustained=(8, 400)) == ""

    def test_neither_fires_below_its_sample(self) -> None:
        """Four bounces from twenty-five must not pause anything, in either
        window. It is the number that started this and it is not evidence."""
        assert should_auto_pause(0, 4, 25, sustained=(4, 25)) == ""

    def test_consecutive_failures_still_win(self) -> None:
        assert "consecutive" in should_auto_pause(5, 0, 0)

    def test_the_reason_names_the_window(self) -> None:
        """On a phone, a pause reason is all you get."""
        hourly = should_auto_pause(0, 6, 20)
        weekly = should_auto_pause(0, 0, 0, sustained=(30, 400))
        assert "hour" in hourly and "hour" not in weekly
        assert "7 days" in weekly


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
        assert should_auto_pause(0, 0, 0, sustained=(16, 400)) == ""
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
