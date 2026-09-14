"""Sending statistics, and the filters that narrow them.

``send_stats`` had no test at all, which is how it came to apply its own ``days``
window to two of its six outputs. ``by_source``, ``by_template``, ``replied`` and
``sent_total`` had no window clause, so ``bounce_rate`` divided a windowed
numerator by a lifetime denominator, and the daily digest called
``send_stats(days=1)`` and printed lifetime totals under the word "Yesterday".

The first test here is written so that a *future* output added without a filter
fails it, rather than passing until somebody notices the number looks wrong.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.db.models import (
    Campaign,
    Recipient,
    RecipientStatus,
    Send,
    SendStatus,
    Source,
    Template,
)
from app.db.repositories import (
    daily_activity,
    recent_bounce_rate,
    send_stats,
    variant_performance,
)
from tests.ui_source import JS

REPO = Path(__file__).resolve().parent.parent

#: Every key of the payload that carries a number narrowed by the filters. A new
#: one added here without wiring the filter through fails `test_every_number`.
NARROWED = ("sent_total", "contacted", "replied", "bounced")


@pytest.fixture
def corpus(app_db):  # type: ignore[no-untyped-def]
    """Two campaigns, two steps, and sends on both sides of the window.

    Deliberately arranged so that no two filters select the same rows: a filter
    that is silently ignored cannot coincidentally produce the right answer.
    """
    now = datetime.now()
    with app_db.session_scope() as session:
        source = Source(filename="corpus.pdf", sha256="x", kind="pdf")
        old_campaign = Campaign(name="old", state="done")
        new_campaign = Campaign(name="new", state="done")
        session.add_all([source, old_campaign, new_campaign])
        session.flush()

        initial = session.query(Template).filter(Template.name == "en_initial").one()
        followup = session.query(Template).filter(Template.name == "en_followup1").one()

        def recipient(email: str, status: str) -> Recipient:
            local, domain = email.split("@")
            row = Recipient(
                email=email,
                source_id=source.id,
                domain=domain,
                local_part=local,
                quality="clean",
                status=status,
            )
            session.add(row)
            session.flush()
            return row

        # In the window, new campaign: 2 initial (1 replied), 1 follow-up.
        a = recipient("a@one.tn", RecipientStatus.REPLIED.value)
        b = recipient("b@two.tn", RecipientStatus.SENT.value)
        session.add_all(
            [
                Send(recipient_id=a.id, campaign_id=new_campaign.id,
                     template_id=initial.id, step=0,
                     status=SendStatus.SENT.value, sent_at=now - timedelta(days=1)),
                Send(recipient_id=b.id, campaign_id=new_campaign.id,
                     template_id=initial.id, step=0,
                     status=SendStatus.SENT.value, sent_at=now - timedelta(days=1)),
                Send(recipient_id=a.id, campaign_id=new_campaign.id,
                     template_id=followup.id, step=1,
                     status=SendStatus.SENT.value, sent_at=now - timedelta(days=1)),
            ]
        )

        # Outside the window, old campaign: 1 initial, plus a bounce.
        c = recipient("c@three.tn", RecipientStatus.SENT.value)
        d = recipient("d@four.tn", RecipientStatus.BOUNCED.value)
        session.add_all(
            [
                Send(recipient_id=c.id, campaign_id=old_campaign.id,
                     template_id=initial.id, step=0,
                     status=SendStatus.SENT.value, sent_at=now - timedelta(days=60)),
                Send(recipient_id=d.id, campaign_id=old_campaign.id,
                     template_id=initial.id, step=0,
                     status=SendStatus.BOUNCED.value, sent_at=now - timedelta(days=60)),
            ]
        )
        session.flush()
        ids = {"old": old_campaign.id, "new": new_campaign.id}
    return app_db, ids


class TestEveryOutputRespectsEveryFilter:
    def test_all_time_sees_everything(self, corpus) -> None:  # type: ignore[no-untyped-def]
        app_db, _ = corpus
        with app_db.session_scope() as session:
            everything = send_stats(session, days=None)
        assert everything["sent_total"] == 4
        assert everything["replied"] == 1
        assert everything["bounced"] == 1

    def test_the_window_narrows_every_number(self, corpus) -> None:  # type: ignore[no-untyped-def]
        """Four of these six used to ignore `days` entirely."""
        app_db, _ = corpus
        with app_db.session_scope() as session:
            recent = send_stats(session, days=30)
            everything = send_stats(session, days=None)

        assert recent["sent_total"] == 3, "sent_total ignored the window"
        assert recent["bounced"] == 0, "the only bounce is 60 days old"
        for key in NARROWED:
            assert recent[key] <= everything[key], f"{key} grew when the window shrank"
        # The breakdowns too, not only the headline numbers.
        assert sum(t["sent"] for t in recent["by_template"]) == 3
        assert sum(s["sent"] for s in recent["by_source"]) == 3

    def test_the_campaign_filter_narrows_every_number(self, corpus) -> None:  # type: ignore[no-untyped-def]
        app_db, ids = corpus
        with app_db.session_scope() as session:
            new = send_stats(session, days=None, campaign_id=ids["new"])
            old = send_stats(session, days=None, campaign_id=ids["old"])

        assert new["sent_total"] == 3 and new["replied"] == 1 and new["bounced"] == 0
        assert old["sent_total"] == 1 and old["replied"] == 0 and old["bounced"] == 1
        # The two campaigns partition the sends: nothing is double counted or lost.
        assert new["sent_total"] + old["sent_total"] == 4

    def test_the_step_filter_partitions_the_sends(self, corpus) -> None:  # type: ignore[no-untyped-def]
        """`Send.step` carries this and nothing read it, so "do follow-ups earn
        replies?" had no answer anywhere."""
        app_db, _ = corpus
        with app_db.session_scope() as session:
            initial = send_stats(session, days=None, step=0)
            followups = send_stats(session, days=None, step=1)
            everything = send_stats(session, days=None)

        assert initial["sent_total"] == 3
        assert followups["sent_total"] == 1
        assert initial["sent_total"] + followups["sent_total"] == everything["sent_total"]

    def test_any_follow_up_is_selectable_as_one_filter(self, corpus) -> None:  # type: ignore[no-untyped-def]
        """With FOLLOWUP_DAYS=7,21 a follow-up is step 1 *or* 2, so "follow-ups
        only" cannot be a single number. A negative step means any of them."""
        app_db, _ = corpus
        with app_db.session_scope() as session:
            any_followup = send_stats(session, days=None, step=-1)
            just_one = send_stats(session, days=None, step=1)
            initial = send_stats(session, days=None, step=0)
            everything = send_stats(session, days=None)

        assert any_followup["sent_total"] == just_one["sent_total"] == 1
        assert initial["sent_total"] + any_followup["sent_total"] == everything["sent_total"]

    def test_an_empty_campaign_reports_zero_not_lifetime(self, corpus) -> None:  # type: ignore[no-untyped-def]
        """The failure mode a half-applied filter produces: a screen that looks
        filtered while most of its numbers are lifetime."""
        app_db, _ = corpus
        with app_db.session_scope() as session:
            empty = send_stats(session, days=None, campaign_id=999_999)

        for key in NARROWED:
            assert empty[key] == 0, f"{key} ignored the campaign filter"
        assert empty["by_template"] == []
        assert empty["by_source"] == []
        assert empty["reply_rate"] == 0.0 and empty["bounce_rate"] == 0.0


class TestTheRatesShareADenominator:
    def test_both_rates_are_over_the_people_contacted(self, corpus) -> None:  # type: ignore[no-untyped-def]
        """`bounce_rate` was a windowed numerator over a lifetime denominator,
        and then a count of people over a count of *messages*.

        Both rates now divide by `contacted`. A recipient with an initial and two
        follow-ups is three send rows and one person; dividing bounced people by
        sent messages made the same bad list look better the longer it had been
        followed up.
        """
        app_db, _ = corpus
        with app_db.session_scope() as session:
            for stats in (
                send_stats(session, days=None),
                send_stats(session, days=30),
                send_stats(session, days=None, step=0),
            ):
                people = stats["contacted"]
                if not people:
                    continue
                assert stats["reply_rate"] == pytest.approx(stats["replied"] / people, abs=1e-4)
                assert stats["bounce_rate"] == pytest.approx(stats["bounced"] / people, abs=1e-4)

    def test_contacted_never_exceeds_messages_sent(self, corpus) -> None:  # type: ignore[no-untyped-def]
        """One person can receive several messages; nobody receives less than
        one. If this inverts, the two counts have been swapped somewhere."""
        app_db, _ = corpus
        with app_db.session_scope() as session:
            stats = send_stats(session, days=None)
            assert 0 < stats["contacted"] <= stats["sent_total"]

    def test_the_auto_pause_check_counts_the_same_way(self, corpus) -> None:  # type: ignore[no-untyped-def]
        """The threshold that pauses a campaign has to mean the number on the
        screen. It counted send rows while the screens counted people, so the
        same list read safer to the guard than to the operator."""
        app_db, _ = corpus
        with app_db.session_scope() as session:
            bounced, contacted = recent_bounce_rate(session, hours=24 * 3650)
            stats = send_stats(session, days=None)
            assert (bounced, contacted) == (stats["bounced"], stats["contacted"])


class TestTheChartsNarrowWithTheTables:
    def test_the_payload_carries_its_own_series(self, corpus) -> None:  # type: ignore[no-untyped-def]
        """The Stats screen took its two charts from `/dashboard`, which knows
        nothing about any filter, so filtering narrowed the tables and left the
        charts showing everything."""
        app_db, ids = corpus
        with app_db.session_scope() as session:
            stats = send_stats(session, days=None, campaign_id=ids["new"])

        assert "daily" in stats and "variants" in stats
        assert sum(d["sent"] for d in stats["daily"]) == 3
        assert sum(v["sent"] for v in stats["variants"]) == 3

    def test_the_series_helpers_filter_too(self, corpus) -> None:  # type: ignore[no-untyped-def]
        app_db, ids = corpus
        with app_db.session_scope() as session:
            assert sum(d["sent"] for d in daily_activity(session, days=365)) == 4
            narrowed = daily_activity(session, days=365, campaign_id=ids["new"])
            assert sum(d["sent"] for d in narrowed) == 3
            assert sum(v["sent"] for v in variant_performance(session, step=1)) == 1


class TestTheFrontendContract:
    """P7: the A/B rotation panel read `stats.variants`, and `/stats` returned
    `by_template`. `|| []` swallowed the undefined, so every row showed
    `0 sent · 0 replies · —` permanently instead of raising."""

    def test_every_key_the_browser_reads_exists(self, corpus) -> None:  # type: ignore[no-untyped-def]

        app_db, _ = corpus
        with app_db.session_scope() as session:
            stats = send_stats(session)

        js = JS

        for key in ("sent_total", "replied", "reply_rate", "bounced", "bounce_rate",
                    "by_template", "by_source", "variants", "daily"):
            assert key in stats, f"the payload lost {key}"
            assert f".{key}" in js or f"'{key}'" in js, f"nothing reads {key}"

    def test_variants_and_by_template_are_the_same_numbers(self, corpus) -> None:  # type: ignore[no-untyped-def]
        """Two names for one series, because the charts and the tables both want
        it. They must never diverge."""
        app_db, _ = corpus
        with app_db.session_scope() as session:
            stats = send_stats(session, days=None)
        assert stats["variants"] == stats["by_template"]


class TestTheQueriesRunOnPostgresToo:
    """The suite runs on SQLite; production is Postgres. `by_step` grouped by a
    CASE written out three times, so SQLAlchemy bound a fresh parameter set for
    each and Postgres refused it as "column sends.step must appear in the GROUP
    BY clause" - while SQLite accepted it and every test passed.
    """

    def test_the_step_grouping_is_one_shared_expression(self) -> None:
        """Structural, because the failure is server-side and a SQLite test
        cannot reproduce it: the same object must reach SELECT, GROUP BY and
        ORDER BY, or Postgres sees three different expressions."""
        from app.db import repositories

        source = Path(repositories.__file__).read_text(encoding="utf-8")
        body = source.split("    by_step = [", 1)[1].split("\n    ]", 1)[0]
        assert body.count("_STEP_GROUP") == 3, (
            "the step grouping must reuse one expression object in all three clauses"
        )
        assert "case((Send.step == 0" not in body, (
            "the CASE is written inline again - that is the shape Postgres rejects"
        )

    def test_it_compiles_for_postgres(self) -> None:
        """Not a substitute for the check above, but it catches anything the
        dialect cannot render at all."""
        from sqlalchemy import select
        from sqlalchemy.dialects import postgresql

        from app.db.repositories import _STEP_GROUP

        compiled = select(_STEP_GROUP).compile(dialect=postgresql.dialect())
        assert "CASE" in str(compiled)


def _dead(email: str):  # type: ignore[no-untyped-def]
    """A permanent failure for ``email``, as `failed_recipient` would report it."""
    from app.inbox.bounces import Failure

    return Failure(
        address=email, permanent=True, code="5.1.1", reason="no_mailbox",
        detail="5.1.1 Address not found",
    )


class TestABounceBelongsToACampaign:
    """A bounce was recorded with no campaign, so every per-campaign figure
    excluded it: the rate read 0.0% however many addresses had died, and the
    funnel - which draws Delivered as sent minus bounced - showed no leak."""

    def _bounced(self, session, campaign_id: int, email: str = "dead@gone.tn"):  # type: ignore[no-untyped-def]
        from app.db.models import Recipient, RecipientStatus, Send, SendStatus
        from app.inbox.bounces import BounceReport, _apply

        local, domain = email.split("@")
        recipient = Recipient(
            email=email, domain=domain, local_part=local,
            quality="clean", status=RecipientStatus.SENT.value,
        )
        session.add(recipient)
        session.flush()
        session.add(
            Send(
                recipient_id=recipient.id, campaign_id=campaign_id, step=0,
                status=SendStatus.SENT.value, sent_at=datetime.now(),
            )
        )
        session.flush()
        _apply(session, _dead(email), BounceReport())
        session.flush()
        return recipient

    def test_the_bounce_carries_the_campaign_of_the_message_that_bounced(self, corpus) -> None:  # type: ignore[no-untyped-def]
        from app.db.models import Send, SendStatus

        app_db, ids = corpus
        with app_db.session_scope() as session:
            recipient = self._bounced(session, ids["new"])
            row = (
                session.query(Send)
                .filter(Send.recipient_id == recipient.id,
                        Send.status == SendStatus.BOUNCED.value)
                .one()
            )
            assert row.campaign_id == ids["new"], "the bounce has no campaign"

    def test_the_campaign_bounce_rate_is_no_longer_zero(self, corpus) -> None:  # type: ignore[no-untyped-def]
        app_db, ids = corpus
        with app_db.session_scope() as session:
            self._bounced(session, ids["new"])
            stats = send_stats(session, days=None, campaign_id=ids["new"])
        assert stats["bounced"] == 1
        assert stats["bounce_rate"] > 0

    def test_the_funnel_can_show_a_leak(self, corpus) -> None:  # type: ignore[no-untyped-def]
        """`funnelChart` computes delivered as sent minus bounced. With the
        bounce unattributed that subtraction was always zero, so the one chart
        whose whole purpose is showing where the list leaks drew a straight
        line."""
        app_db, ids = corpus
        with app_db.session_scope() as session:
            self._bounced(session, ids["new"])
            stats = send_stats(session, days=None, campaign_id=ids["new"])
        delivered = stats["contacted"] - stats["bounced"]
        assert delivered < stats["contacted"]

    def test_a_bounce_with_no_prior_send_is_left_alone(self, corpus) -> None:  # type: ignore[no-untyped-def]
        """Attribution guesses nothing. An address that bounced without a send
        row to point at keeps a null campaign rather than being attached to
        whichever campaign happens to be running."""
        from app.db.models import Recipient, RecipientStatus, Send, SendStatus
        from app.inbox.bounces import BounceReport, _apply

        app_db, _ = corpus
        with app_db.session_scope() as session:
            orphan = Recipient(
                email="never@sent.tn", domain="sent.tn", local_part="never",
                quality="clean", status=RecipientStatus.SENT.value,
            )
            session.add(orphan)
            session.flush()
            _apply(session, _dead("never@sent.tn"), BounceReport())
            session.flush()
            row = (
                session.query(Send)
                .filter(Send.recipient_id == orphan.id,
                        Send.status == SendStatus.BOUNCED.value)
                .one()
            )
            assert row.campaign_id is None


class TestOneBounceRateEverywhere:
    """The product showed three different bounce rates under one name.

    Stats divided bounced people by sent *messages*, the dashboard divided by
    people but counted blocked addresses among them, and the auto-pause check
    counted send rows over the last hour. All three now divide bounced people by
    people actually written to.
    """

    def test_the_dashboard_and_stats_agree(self, corpus) -> None:  # type: ignore[no-untyped-def]
        from app.db.repositories import overall_progress, recipients_by_status

        app_db, _ = corpus
        with app_db.session_scope() as session:
            stats = send_stats(session, days=None)
            progress = overall_progress(session, recipients_by_status(session))
        assert progress["contacted"] == stats["contacted"]
        dashboard_rate = progress["bounced"] / progress["contacted"]
        assert dashboard_rate == pytest.approx(stats["bounce_rate"], abs=1e-4)

    def test_a_blocked_address_was_never_contacted(self, corpus) -> None:
        """Blocked means "I decided never to write to them", which is the
        opposite of having written to them. Counted as contacted it inflated the
        denominator and quietly shrank the bounce rate."""
        from app.db.models import Recipient, RecipientStatus
        from app.db.repositories import overall_progress, recipients_by_status

        app_db, _ = corpus
        with app_db.session_scope() as session:
            before = overall_progress(session, recipients_by_status(session))
            session.add(
                Recipient(
                    email="never@blocked.tn", domain="blocked.tn", local_part="never",
                    quality="clean", status=RecipientStatus.BLOCKED.value,
                )
            )
            session.flush()
            after = overall_progress(session, recipients_by_status(session))

        assert after["contacted"] == before["contacted"], "blocking counted as contact"
        assert after["blocked"] == before["blocked"] + 1

    def test_the_three_buckets_partition_the_list(self, corpus) -> None:
        """Work done, work refused, work left. If these stop summing, one of the
        numbers on the dashboard is describing a different list from the others."""
        from app.db.repositories import overall_progress, recipients_by_status

        app_db, _ = corpus
        with app_db.session_scope() as session:
            p = overall_progress(session, recipients_by_status(session))
        assert p["contacted"] + p["blocked"] + p["remaining"] == p["total"]


class TestACampaignKnowsWhoAnsweredIt:
    """Every reply number in the product is `Recipient.status == 'replied'`.
    An automatic reply never sets that status - deliberately, so an out-of-office
    cannot cancel the follow-ups - so it was counted nowhere and shown nowhere.

    Campaign #9 had eight replies and every number said five, with nothing
    anywhere saying which three were missing or why.
    """

    def _campaign_with_replies(self, session, kinds: list[str], tag: str = "a"):  # type: ignore[no-untyped-def]
        """One campaign, one send per reply, one reply per kind given.

        ``tag`` keeps the addresses distinct between campaigns: `recipients.email`
        is unique, and one address answering two campaigns is a different test.
        """
        from app.db.models import Campaign, Reply

        campaign = Campaign(name=f"answered-{tag}", state="done")
        session.add(campaign)
        template = session.query(Template).filter(Template.name == "en_initial").one()
        session.flush()

        now = datetime.now()
        for index, kind in enumerate(kinds):
            recipient = Recipient(
                email=f"rh{index}@{tag}company{index}.tn", domain=f"{tag}company{index}.tn",
                local_part=f"rh{index}", quality="clean",
                # Only a human reply moves the status, which is the whole point.
                status=(RecipientStatus.SENT.value if kind == "auto"
                        else RecipientStatus.REPLIED.value),
            )
            session.add(recipient)
            session.flush()
            send = Send(
                campaign_id=campaign.id, recipient_id=recipient.id, template_id=template.id,
                step=0, status=SendStatus.SENT.value, sent_at=now - timedelta(days=1),
            )
            session.add(send)
            session.flush()
            session.add(Reply(
                recipient_id=recipient.id, send_id=send.id, from_email=recipient.email,
                message_id=f"<{tag}-{index}@x>", subject="Re: Candidature", body="...",
                kind=kind, received_at=now - timedelta(hours=index),
            ))
        session.flush()
        return campaign

    def test_it_counts_what_actually_arrived(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.repositories import campaign_outcome

        with app_db.session_scope() as session:
            campaign = self._campaign_with_replies(
                session, ["unknown", "unknown", "on_file", "auto", "auto"]
            )
            outcome = campaign_outcome(session, campaign.id)

        assert outcome["replies_total"] == 5, "replies that arrived were not counted"
        assert outcome["replies_auto"] == 2

    def test_the_rate_still_counts_people_only(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The reason the two numbers differ. An out-of-office in the rate would
        inflate the one number that says whether any of this is working."""
        from app.db.repositories import campaign_outcome

        with app_db.session_scope() as session:
            campaign = self._campaign_with_replies(session, ["unknown", "auto", "auto"])
            outcome = campaign_outcome(session, campaign.id)

        assert outcome["replied"] == 1, "an automatic reply was counted as a person"
        assert outcome["replies_total"] == 3
        assert outcome["reply_rate"] == pytest.approx(1 / 3, abs=1e-4)

    def test_it_names_the_addresses_newest_first(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.repositories import campaign_outcome

        with app_db.session_scope() as session:
            campaign = self._campaign_with_replies(session, ["unknown", "on_file", "auto"])
            outcome = campaign_outcome(session, campaign.id)

        repliers = outcome["repliers"]
        assert [r["email"] for r in repliers] == [
            "rh0@acompany0.tn", "rh1@acompany1.tn", "rh2@acompany2.tn"
        ]
        assert repliers[0]["received_at"] > repliers[2]["received_at"]
        assert repliers[0]["subject"] == "Re: Candidature"

    def test_automatic_is_flagged_not_left_to_be_re_derived(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Two screens each deciding for themselves what `kind` means is how they
        start disagreeing about what counts."""
        from app.db.repositories import campaign_outcome

        with app_db.session_scope() as session:
            campaign = self._campaign_with_replies(session, ["unknown", "auto"])
            flags = {r["email"]: r["automatic"] for r in campaign_outcome(
                session, campaign.id)["repliers"]}

        assert flags == {"rh0@acompany0.tn": False, "rh1@acompany1.tn": True}

    def test_a_reply_belongs_to_the_campaign_that_earned_it(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.repositories import campaign_outcome

        with app_db.session_scope() as session:
            first = self._campaign_with_replies(session, ["unknown"], tag="first")
            second = self._campaign_with_replies(session, ["unknown", "auto"], tag="second")
            assert campaign_outcome(session, first.id)["replies_total"] == 1
            assert campaign_outcome(session, second.id)["replies_total"] == 2

    def test_a_campaign_nobody_answered_reports_zero(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.models import Campaign
        from app.db.repositories import campaign_outcome

        with app_db.session_scope() as session:
            campaign = Campaign(name="silent", state="done")
            session.add(campaign)
            session.flush()
            outcome = campaign_outcome(session, campaign.id)

        assert outcome["replies_total"] == 0
        assert outcome["replies_auto"] == 0
        assert outcome["repliers"] == []

    def test_the_list_is_capped(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """A long campaign should not put a thousand rows through the report."""
        from app.db.repositories import REPLY_LIST_LIMIT, campaign_outcome

        with app_db.session_scope() as session:
            campaign = self._campaign_with_replies(
                session, ["unknown"] * (REPLY_LIST_LIMIT + 5)
            )
            outcome = campaign_outcome(session, campaign.id)

        assert len(outcome["repliers"]) == REPLY_LIST_LIMIT
        # The chart counts separately, or it would chart fifty of fifty-five and
        # call that the total.
        assert outcome["replies_total"] == REPLY_LIST_LIMIT + 5


class TestTheReplyListNarrowsWithTheScreen:
    """`send_filters` exists so "the next statistic added here is correct by
    default" - every query in `send_stats` applies the same list, because an
    earlier version windowed two of six outputs and left the rest lifetime.

    A reply list that ignored the filters would be the same defect wearing new
    clothes: the Stats screen would narrow its tables and show every reply ever
    received underneath them.
    """

    def _reply_to(self, session, campaign, email, *, kind="unknown", step=0, days_ago=0):  # type: ignore[no-untyped-def]
        from app.db.models import Reply

        template = session.query(Template).filter(Template.name == "en_initial").one()
        local, domain = email.split("@")
        recipient = Recipient(
            email=email, domain=domain, local_part=local, quality="clean",
            status=(RecipientStatus.SENT.value if kind == "auto"
                    else RecipientStatus.REPLIED.value),
        )
        session.add(recipient)
        session.flush()
        when = datetime.now() - timedelta(days=days_ago)
        send = Send(
            campaign_id=campaign.id if campaign else None, recipient_id=recipient.id,
            template_id=template.id, step=step, status=SendStatus.SENT.value, sent_at=when,
        )
        session.add(send)
        session.flush()
        session.add(Reply(
            recipient_id=recipient.id, send_id=send.id, from_email=email,
            message_id=f"<{email}-{step}@x>", subject="Re: Candidature", body="...",
            kind=kind, received_at=when,
        ))
        session.flush()

    def _two_campaigns(self, session):  # type: ignore[no-untyped-def]
        from app.db.models import Campaign

        one = Campaign(name="one", state="done")
        two = Campaign(name="two", state="done")
        session.add_all([one, two])
        session.flush()
        self._reply_to(session, one, "a@one.tn")
        self._reply_to(session, one, "b@one.tn", kind="auto")
        self._reply_to(session, two, "c@two.tn")
        return one, two

    def test_the_campaign_filter_narrows_it(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.repositories import send_stats

        with app_db.session_scope() as session:
            one, two = self._two_campaigns(session)
            assert {r["email"] for r in send_stats(
                session, days=None, campaign_id=one.id)["repliers"]} == {
                    "a@one.tn", "b@one.tn"}
            assert {r["email"] for r in send_stats(
                session, days=None, campaign_id=two.id)["repliers"]} == {"c@two.tn"}

    def test_with_no_campaign_it_shows_every_one(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The screen's default. A reply carries its campaign so the row still
        says which, without having to go and look it up."""
        from app.db.repositories import send_stats

        with app_db.session_scope() as session:
            self._two_campaigns(session)
            repliers = send_stats(session, days=None)["repliers"]

        assert len(repliers) == 3
        assert {r["campaign"] for r in repliers} == {"one", "two"}

    def test_the_period_filter_narrows_it(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.models import Campaign
        from app.db.repositories import send_stats

        with app_db.session_scope() as session:
            campaign = Campaign(name="windowed", state="done")
            session.add(campaign)
            session.flush()
            self._reply_to(session, campaign, "recent@x.tn", days_ago=1)
            self._reply_to(session, campaign, "old@x.tn", days_ago=60)

            assert len(send_stats(session, days=None)["repliers"]) == 2
            assert [r["email"] for r in send_stats(session, days=7)["repliers"]] == [
                "recent@x.tn"
            ]

    def test_the_message_filter_narrows_it(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.models import Campaign
        from app.db.repositories import send_stats

        with app_db.session_scope() as session:
            campaign = Campaign(name="stepped", state="done")
            session.add(campaign)
            session.flush()
            self._reply_to(session, campaign, "first@x.tn", step=0)
            self._reply_to(session, campaign, "chased@x.tn", step=1)

            assert [r["email"] for r in send_stats(
                session, days=None, step=0)["repliers"]] == ["first@x.tn"]
            assert [r["email"] for r in send_stats(
                session, days=None, step=-1)["repliers"]] == ["chased@x.tn"]

    def test_the_kind_counts_narrow_too(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The chart is drawn from these, so a filter the counts ignored would
        put a picture of everything above a table of one campaign."""
        from app.db.repositories import send_stats

        with app_db.session_scope() as session:
            one, _ = self._two_campaigns(session)
            everything = send_stats(session, days=None)
            just_one = send_stats(session, days=None, campaign_id=one.id)

        assert everything["by_reply_kind"] == {"unknown": 2, "auto": 1}
        assert just_one["by_reply_kind"] == {"unknown": 1, "auto": 1}
        assert just_one["replies_total"] == 2 and just_one["replies_auto"] == 1

    def test_the_two_screens_cannot_disagree(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """`campaign_outcome` grew its own copy of this arithmetic, and one day
        later Stats and the campaign screen described the same campaign
        differently. It reads `send_stats` now, and this says so."""
        from app.db.repositories import campaign_outcome, send_stats

        with app_db.session_scope() as session:
            one, _ = self._two_campaigns(session)
            stats = send_stats(session, days=None, campaign_id=one.id)
            report = campaign_outcome(session, one.id)

        for key in ("replies_total", "replies_auto", "by_reply_kind"):
            assert report[key] == stats[key], f"{key} differs between the two screens"
        assert [r["email"] for r in report["repliers"]] == [
            r["email"] for r in stats["repliers"]
        ]


class TestAFollowUpBelongsToItsCampaign:
    """`_send_due_followup` recorded its send with `campaign=None`, so a
    follow-up belonged to no campaign: its bounce counted against nothing, and a
    reply to it could not be shown under the campaign that earned it.

    That is not cosmetic. The scheduler runs follow-ups first because "follow-ups
    are where most replies come from", and JAGOS had 278 of them scheduled with
    none sent yet - so every reply they earn would have been unattributable.
    """

    def test_a_reply_to_a_follow_up_lands_under_its_campaign(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The behaviour, not the call site: a follow-up send that carries its
        campaign puts the reply it earns on that campaign's screen."""
        from app.db.models import Campaign, Reply
        from app.db.repositories import campaign_outcome

        with app_db.session_scope() as session:
            campaign = Campaign(name="chaser", state="running")
            session.add(campaign)
            template = session.query(Template).filter(Template.name == "en_initial").one()
            session.flush()

            recipient = Recipient(
                email="rh@chased.tn", domain="chased.tn", local_part="rh",
                quality="clean", status=RecipientStatus.REPLIED.value,
            )
            session.add(recipient)
            session.flush()
            # A follow-up: step 1, and carrying the campaign that scheduled it.
            send = Send(
                campaign_id=campaign.id, recipient_id=recipient.id, template_id=template.id,
                step=1, status=SendStatus.SENT.value, sent_at=datetime.now(),
            )
            session.add(send)
            session.flush()
            session.add(Reply(
                recipient_id=recipient.id, send_id=send.id, from_email=recipient.email,
                message_id="<chase@x>", subject="Re: Candidature", body="...",
                kind="unknown", received_at=datetime.now(),
            ))
            session.flush()

            outcome = campaign_outcome(session, campaign.id)

        assert [r["email"] for r in outcome["repliers"]] == ["rh@chased.tn"]
        assert outcome["replies_total"] == 1

    def test_the_call_site_no_longer_discards_the_campaign(self) -> None:
        """Asserted against the source, because the alternative is waiting until
        the eleventh of September to find out."""
        source = (REPO / "app" / "sending" / "scheduler.py").read_text(encoding="utf-8")
        block = source.split("def _send_due_followup(", 1)[1].split("\n    @staticmethod", 1)[0]
        assert "campaign=None" not in block, "a follow-up still records no campaign"
        assert "followup.campaign_id" in block


class TestTheRepliesPanelShowsReplies:
    """It read recipient *status*, so it could only ever show a reply the
    scanner had treated as a person answering.

    An automatic one - an out-of-office, a company acknowledging an application -
    was stored with its subject and its body and appeared nowhere at all. That is
    the reported symptom: a reply arrived and the screen that exists to show
    replies did not know about it.
    """

    def _reply(self, session, address: str, kind: str, when: datetime):  # type: ignore[no-untyped-def]
        from app.db.models import Reply

        session.add(Reply(
            from_email=address, message_id=f"<{address}-{kind}-{when.isoformat()}>",
            subject="Re: Candidature", body="...", kind=kind, received_at=when,
        ))
        session.flush()

    def test_an_automatic_reply_is_listed(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.repositories import recent_replies

        now = datetime.now()
        with app_db.session_scope() as session:
            self._reply(session, "job@sampleapps.com", "auto", now)
            listed = recent_replies(session)
        assert [r["email"] for r in listed] == ["job@sampleapps.com"]

    def test_it_is_dated_when_they_wrote_not_when_we_did(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The old query reported `max(sends.sent_at)`, which is a different
        fact and the wrong one on a list of replies."""
        from app.db.repositories import recent_replies

        arrived = datetime.now() - timedelta(hours=3)
        with app_db.session_scope() as session:
            self._reply(session, "rh@acmetel.com.tn", "interest", arrived)
            listed = recent_replies(session)
        assert listed[0]["received_at"].startswith(arrived.isoformat()[:16])

    def test_the_newest_is_first(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.repositories import recent_replies

        now = datetime.now()
        with app_db.session_scope() as session:
            self._reply(session, "old@a.tn", "unknown", now - timedelta(days=2))
            self._reply(session, "new@b.tn", "unknown", now)
            listed = recent_replies(session)
        assert [r["email"] for r in listed] == ["new@b.tn", "old@a.tn"]

    def test_a_reply_with_no_recipient_row_still_lists(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """`recipient_id` is nullable, and an inner join would silently drop
        exactly the replies that are hardest to account for."""
        from app.db.repositories import recent_replies

        with app_db.session_scope() as session:
            self._reply(session, "sarah@sampleapps.com", "unknown", datetime.now())
            listed = recent_replies(session)
        assert listed[0]["domain"] == "sampleapps.com"


class TestTheFeedKeepsWhatHappened:
    """Fifteen rows, and the inbox scanner writes one every fifteen minutes -
    four an hour, forever. A reply notice was pushed off the bottom within four
    hours, which is how a recorded reply became one nobody could find."""

    def _scan(self, app_db, monkeypatch, messages: list) -> None:  # type: ignore[no-untyped-def]
        import contextlib as _contextlib

        from app.inbox.replies import scan_replies
        from app.settings import get_settings

        @_contextlib.contextmanager
        def fake_mailbox(_settings, folder="INBOX"):  # type: ignore[no-untyped-def]
            yield object()

        monkeypatch.setattr("app.inbox.replies.mailbox", fake_mailbox)
        monkeypatch.setattr(
            "app.inbox.replies.search_since",
            lambda _c, _criteria, **_kw: [str(i).encode() for i in range(len(messages))],
        )
        monkeypatch.setattr(
            "app.inbox.replies.fetch", lambda _c, uid: messages[int(uid.decode())]
        )
        with app_db.session_scope() as session:
            scan_replies(session, get_settings())

    def test_a_scan_that_found_nothing_is_kept_out_of_the_feed(  # type: ignore[no-untyped-def]
        self, app_db, monkeypatch
    ) -> None:
        from app.db.repositories import DEBUG, recent_events

        self._scan(app_db, monkeypatch, [])
        with app_db.session_scope() as session:
            assert recent_events(session, exclude_levels=(DEBUG,)) == []
            assert len(recent_events(session)) == 1, "the row itself must still exist"

    def test_but_last_inbox_scan_still_sees_it(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Hiding the heartbeat must not put the dashboard back to reporting an
        inbox that has never been read."""
        from app.db.repositories import last_event

        self._scan(app_db, monkeypatch, [])
        with app_db.session_scope() as session:
            assert last_event(session, "inbox.scanned") is not None

    def test_a_failed_scan_is_shown(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Not reaching the mailbox is the first thing to know when a reply does
        not show up."""
        from app.db.repositories import DEBUG, recent_events
        from app.inbox.client import ImapError
        from app.inbox.replies import scan_replies
        from app.settings import get_settings

        def explode(*_args, **_kwargs):  # type: ignore[no-untyped-def]
            raise ImapError("cannot reach imap.gmail.com")

        monkeypatch.setattr("app.inbox.replies.mailbox", explode)
        with app_db.session_scope() as session:
            scan_replies(session, get_settings())
            assert len(recent_events(session, exclude_levels=(DEBUG,))) == 1

    def test_the_reply_survives_a_day_of_empty_scans(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The whole point: ninety-six heartbeats must not bury the one event
        that mattered. Filtering after a fixed over-fetch would still lose it."""
        from app.db.models import Event
        from app.db.repositories import DEBUG, recent_events

        with app_db.session_scope() as session:
            session.add(Event(kind="reply.received", level="high",
                              message="Reply from job@sampleapps.com - check your inbox"))
            session.flush()
        for _ in range(96):
            self._scan(app_db, monkeypatch, [])
        with app_db.session_scope() as session:
            shown = recent_events(session, limit=15, exclude_levels=(DEBUG,))
        assert [e.kind for e in shown] == ["reply.received"]


class TestWhichMessageEarnedTheReply:
    """One reply used to credit every template that person had received.

    `variant_performance` counted `Recipient.status == 'replied'` per template - a
    current fact about a person, not a record of what they answered - so an
    initial message and two follow-ups each scored the same single reply, and a
    four-template campaign reported four replies for one. Its own docstring
    called fixing that "a different piece of work"; `Send.message_id` is what
    made it this one.
    """

    def _thread(self, session, *, answered_step: int | None):  # type: ignore[no-untyped-def]
        """One person, three messages, and a reply to whichever step is named."""
        from app.db.models import (
            Recipient,
            RecipientStatus,
            Reply,
            ReplyKind,
            Send,
            SendStatus,
            Template,
        )

        templates = {
            step: session.query(Template).filter(Template.step == step).first()
            for step in (0, 1, 2)
        }
        recipient = Recipient(
            email="rh@threaded.tn", domain="threaded.tn", local_part="rh",
            quality="clean", status=RecipientStatus.REPLIED.value,
        )
        session.add(recipient)
        session.flush()

        sends = {}
        for step in (0, 1, 2):
            send = Send(
                recipient_id=recipient.id, template_id=templates[step].id, step=step,
                status=SendStatus.SENT.value, message_id=f"<step{step}@mailer.test>",
            )
            session.add(send)
            session.flush()
            sends[step] = send

        if answered_step is not None:
            session.add(Reply(
                recipient_id=recipient.id, send_id=sends[answered_step].id,
                from_email="rh@threaded.tn", message_id="<their-reply@theirs>",
                kind=ReplyKind.INTEREST.value, matched_by="in_reply_to",
            ))
        session.flush()
        return sends

    def test_only_the_message_answered_gets_the_credit(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The defect, stated directly: they replied to the initial message, and
        all three templates used to score a reply."""
        with app_db.session_scope() as session:
            self._thread(session, answered_step=0)
            rows = {row["template"]: row for row in variant_performance(session)}

        answered = [name for name, row in rows.items() if row["replied"]]
        assert len(answered) == 1, f"one reply credited to {len(answered)} templates"
        assert rows[answered[0]]["replied"] == 1

    def test_a_reply_to_a_follow_up_credits_the_follow_up(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The measurement this unlocks. `cold-email` reports 55% of replies come
        from follow-ups rather than the initial email, and until now this product
        could not tell you whether that held for you - a reply to follow-up 1
        also credited the initial."""
        with app_db.session_scope() as session:
            self._thread(session, answered_step=1)
            rows = {row["template"]: row for row in variant_performance(session)}

        scored = {name: row["replied"] for name, row in rows.items() if row["replied"]}
        assert len(scored) == 1
        assert "followup1" in next(iter(scored)), f"credited {scored} instead"

    def test_an_automatic_reply_is_not_a_result(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """An out-of-office proves the address works and nothing about the
        writing. A template cannot take credit for one."""
        from app.db.models import Reply, ReplyKind

        with app_db.session_scope() as session:
            self._thread(session, answered_step=0)
            session.query(Reply).one().kind = ReplyKind.AUTO.value
            session.flush()
            rows = variant_performance(session)

        assert sum(row["replied"] for row in rows) == 0

    def test_the_person_level_count_is_untouched(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The split this rests on. "Did this company answer" is a fact about a
        person and stays on `Recipient.status`; only "which message earned it"
        moved. If the headline reply rate had moved too, the change would have
        been a redefinition rather than an attribution."""
        from app.db.repositories import send_stats

        with app_db.session_scope() as session:
            self._thread(session, answered_step=0)
            stats = send_stats(session)

        assert stats["replied"] == 1, "one person replied, however many messages they got"

    def test_every_row_says_how_far_a_verdict_is(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The variant table used to render "5 sent, 1 replied, 20.0%" with no
        qualifier - the same acting-on-noise failure the kind table was taught
        out of. At a 3% baseline a doubling needs about 1,400 per variant."""
        with app_db.session_scope() as session:
            self._thread(session, answered_step=0)
            rows = variant_performance(session)

        for row in rows:
            assert row["sample_needed"] > row["sent"], "three sends is not a verdict"
            assert row["decided"] is False
            assert row["days_remaining"] > 0
            assert row["low"] <= row["reply_rate"] <= row["high"]


class TestWhyTheyBounced:
    """The bounce rate was charted three ways - daily, per source file, per
    address kind - and all three answer "how much". None could answer "what kind
    of problem", because the reason was parsed out of every DSN and discarded.

    They are not the same problem: a rate made of no-such-mailbox says the
    addresses are guesses, and the identical rate made of blocked says the
    account is in trouble and sending more makes it worse.
    """

    def _bounce(self, session, email: str, reason: str, *, has_mx=None):  # type: ignore[no-untyped-def]
        from app.db.models import DomainCheck

        local, domain = email.split("@")
        recipient = Recipient(
            email=email, domain=domain, local_part=local,
            quality="clean", status=RecipientStatus.BOUNCED.value,
        )
        session.add(recipient)
        session.flush()
        session.add(Send(
            recipient_id=recipient.id, step=0,
            status=SendStatus.BOUNCED.value, bounce_reason=reason,
        ))
        if has_mx is not None:
            session.add(DomainCheck(domain=domain, has_mx=has_mx))
        session.flush()

    def test_it_separates_a_list_problem_from_a_reputation_problem(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.repositories import bounces_by_reason

        with app_db.session_scope() as session:
            self._bounce(session, "a@one.tn", "no_mailbox")
            self._bounce(session, "b@two.tn", "no_mailbox")
            self._bounce(session, "c@three.tn", "blocked")
            rows = {r["reason"]: r for r in bounces_by_reason(session)}

        assert rows["no_mailbox"]["count"] == 2
        assert rows["blocked"]["count"] == 1
        assert "list-quality" in rows["no_mailbox"]["means"]
        assert "reputation" in rows["blocked"]["means"]

    def test_not_recorded_is_not_the_same_as_could_not_tell(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """"We did not look" and "we looked and could not tell" are different
        statements, and folding the first into the second would have the chart
        claim knowledge it does not have. Every bounce already in this database
        predates the column, so the distinction is not hypothetical."""
        from app.db.repositories import bounces_by_reason

        with app_db.session_scope() as session:
            self._bounce(session, "a@one.tn", "")          # before the column existed
            self._bounce(session, "b@two.tn", "unknown")   # the DSN carried no code
            rows = {r["reason"]: r for r in bounces_by_reason(session)}

        assert rows[""]["label"] == "Not recorded"
        assert rows["unknown"]["label"] == "Could not tell"
        assert rows[""]["count"] == 1 and rows["unknown"]["count"] == 1

    def test_it_narrows_with_the_filters(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.repositories import bounces_by_reason

        with app_db.session_scope() as session:
            self._bounce(session, "a@one.tn", "no_mailbox")
            everything = bounces_by_reason(session)
            other_step = bounces_by_reason(session, step=1)

        assert sum(r["count"] for r in everything) == 1
        assert sum(r["count"] for r in other_step) == 0, "the step filter was ignored"

    def test_it_says_whether_the_mx_sweep_could_have_known(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The sweep runs every three hours and nothing measured what it
        prevents. A bounce on a live domain is the honest cost of guessing
        addresses; a bounce on a domain already known to have no MX is a bug."""
        from app.db.repositories import bounces_by_mx

        with app_db.session_scope() as session:
            self._bounce(session, "a@live.tn", "no_mailbox", has_mx=True)
            self._bounce(session, "b@live2.tn", "no_mailbox", has_mx=True)
            self._bounce(session, "c@dead.tn", "no_domain", has_mx=False)
            self._bounce(session, "d@never.tn", "no_mailbox")  # never checked
            rows = {r["state"]: r for r in bounces_by_mx(session)}

        assert rows["live"]["count"] == 2
        assert rows["dead"]["count"] == 1
        assert rows["unknown"]["count"] == 1
        assert "no DNS check could have caught" in rows["live"]["means"]


class TestAreTheFollowUpsWorthIt:
    """The panel compared two inflated numbers.

    `by_step` counted the recipient status, so one person who replied scored a
    reply for the initial row *and* the follow-ups row - the same defect fixed in
    `variant_performance`, left behind in the panel whose entire purpose is that
    comparison.
    """

    def _person(self, session, email: str, *, answered_step: int | None):  # type: ignore[no-untyped-def]
        from app.db.models import Reply, ReplyKind

        template = session.query(Template).filter(Template.name == "en_initial").one()
        local, domain = email.split("@")
        recipient = Recipient(
            email=email, domain=domain, local_part=local, quality="clean",
            status=(RecipientStatus.REPLIED.value if answered_step is not None
                    else RecipientStatus.SENT.value),
        )
        session.add(recipient)
        session.flush()
        sends = {}
        for step in (0, 1):
            send = Send(
                recipient_id=recipient.id, template_id=template.id, step=step,
                status=SendStatus.SENT.value, message_id=f"<{email}-{step}@t>",
            )
            session.add(send)
            session.flush()
            sends[step] = send
        if answered_step is not None:
            session.add(Reply(
                recipient_id=recipient.id, send_id=sends[answered_step].id,
                from_email=email, message_id=f"<reply-{email}@theirs>",
                kind=ReplyKind.INTEREST.value, matched_by="in_reply_to",
            ))
        session.flush()

    def test_one_reply_is_not_counted_twice(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The defect, stated directly. They answered the follow-up; the initial
        used to score a reply for it as well."""
        with app_db.session_scope() as session:
            self._person(session, "a@one.tn", answered_step=1)
            rows = {r["group"]: r for r in send_stats(session)["by_step"]}

        assert rows["follow-ups"]["replied"] == 1
        assert rows["initial"]["replied"] == 0, "the initial took credit for a follow-up"

    def test_the_comparison_can_now_be_made(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The question the panel exists for, answerable for the first time:
        published research puts 55% of replies on follow-ups rather than the
        initial email, and this product could not tell you whether that held."""
        with app_db.session_scope() as session:
            self._person(session, "a@one.tn", answered_step=0)
            self._person(session, "b@two.tn", answered_step=1)
            self._person(session, "c@three.tn", answered_step=1)
            rows = {r["group"]: r for r in send_stats(session)["by_step"]}

        assert rows["initial"]["replied"] == 1
        assert rows["follow-ups"]["replied"] == 2
        assert rows["follow-ups"]["reply_rate"] > rows["initial"]["reply_rate"]

    def test_the_person_level_headline_is_unchanged(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Only the message-level split moved. If the headline had moved too this
        would have been a redefinition rather than an attribution."""
        with app_db.session_scope() as session:
            self._person(session, "a@one.tn", answered_step=1)
            stats = send_stats(session)

        assert stats["replied"] == 1, "one person replied, however many messages they got"

    def test_it_reports_bounces_per_step_too(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """A follow-up cannot fail for a reason the initial did not, so a gap
        here is the list decaying between the two rather than anything about the
        message. The panel never had this at all."""
        with app_db.session_scope() as session:
            self._person(session, "a@one.tn", answered_step=None)
            rows = {r["group"]: r for r in send_stats(session)["by_step"]}

        assert "bounce_rate" in rows["initial"]
        assert rows["initial"]["bounced"] == 0


class TestWhatTheModelsAreFed:
    """The queries behind the curve and the control chart.

    The maths is tested against worked examples in `test_analysis.py`. What is
    tested here is the harder half: that the right observations reach it, with
    the right clocks, and that nobody who has simply not replied *yet* is
    recorded as a refusal.
    """

    def _wrote_to(self, session, email: str, hours_ago: float, step: int = 0):  # type: ignore[no-untyped-def]
        from datetime import timedelta

        local, domain = email.split("@")
        recipient = session.query(Recipient).filter(Recipient.email == email).first()
        if recipient is None:
            recipient = Recipient(
                email=email, domain=domain, local_part=local,
                quality="clean", status=RecipientStatus.SENT.value,
            )
            session.add(recipient)
            session.flush()
        send = Send(
            recipient_id=recipient.id, step=step, status=SendStatus.SENT.value,
            sent_at=datetime.now() - timedelta(hours=hours_ago),
            message_id=f"<{email}-{step}@t>",
        )
        session.add(send)
        session.flush()
        return recipient, send

    def _answered(self, session, recipient, send, hours_after: float, kind: str):  # type: ignore[no-untyped-def]
        from datetime import timedelta

        from app.db.models import Reply

        session.add(Reply(
            recipient_id=recipient.id, send_id=send.id, from_email=recipient.email,
            message_id=f"<reply-{recipient.email}-{send.step}@theirs>",
            received_at=send.sent_at + timedelta(hours=hours_after), kind=kind,
        ))
        recipient.status = RecipientStatus.REPLIED.value
        session.flush()

    def test_someone_who_has_not_replied_yet_is_censored_not_refused(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The distinction the whole survival model rests on. Counting them as
        refusals understates the rate; dropping them overstates it."""
        from app.db.repositories import reply_observations

        with app_db.session_scope() as session:
            self._wrote_to(session, "quiet@one.tn", hours_ago=5)
            observations, waiting = reply_observations(session)

        assert observations == [(pytest.approx(5.0, abs=0.1), False)]
        assert waiting == [pytest.approx(5.0, abs=0.1)]

    def test_a_reply_is_timed_from_the_message_it_answers(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Not from first contact. `Reply.send_id` names the message, and a
        reply to a follow-up measured from an initial three weeks earlier is a
        three-week latency that never happened."""
        from app.db.models import ReplyKind
        from app.db.repositories import reply_observations

        with app_db.session_scope() as session:
            recipient, _initial = self._wrote_to(session, "slow@two.tn", hours_ago=500)
            _, followup = self._wrote_to(session, "slow@two.tn", hours_ago=10, step=1)
            self._answered(session, recipient, followup, 2.0, ReplyKind.INTEREST.value)
            observations, _ = reply_observations(session)

        assert observations == [(pytest.approx(2.0, abs=0.05), True)], (
            "measured from the wrong message"
        )

    def test_the_clock_for_the_unanswered_runs_from_their_latest_message(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """A follow-up is a fresh chance at a reply. Timing from first contact
        puts somebody written to again this morning three weeks along the curve,
        past every point a reply has ever been seen - which is how a batch of
        fifty follow-ups came out as zero replies still owed."""
        from app.db.repositories import reply_observations

        with app_db.session_scope() as session:
            self._wrote_to(session, "chased@three.tn", hours_ago=400)
            self._wrote_to(session, "chased@three.tn", hours_ago=3, step=1)
            _, waiting = reply_observations(session)

        assert waiting == [pytest.approx(3.0, abs=0.1)], "the follow-up did not reset the clock"

    def test_an_automatic_reply_does_not_stop_the_clock(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """An out-of-office proves the address works and says nothing about
        whether the company will write back."""
        from app.db.models import ReplyKind
        from app.db.repositories import reply_observations

        with app_db.session_scope() as session:
            recipient, send = self._wrote_to(session, "robot@four.tn", hours_ago=9)
            self._answered(session, recipient, send, 0.1, ReplyKind.AUTO.value)
            observations, waiting = reply_observations(session)

        assert observations == [(pytest.approx(9.0, abs=0.1), False)]
        assert waiting, "an auto-reply retired them from the risk set"

    def test_a_reply_that_predates_its_send_is_dropped(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Migration 0011 put the two timestamps on one clock, so a negative
        latency now means the recency fallback matched the wrong message. It is
        dropped rather than allowed to bend the curve backwards."""
        from datetime import timedelta

        from app.db.models import Reply, ReplyKind
        from app.db.repositories import reply_observations

        with app_db.session_scope() as session:
            recipient, send = self._wrote_to(session, "impossible@five.tn", hours_ago=4)
            session.add(Reply(
                recipient_id=recipient.id, send_id=send.id, from_email=recipient.email,
                message_id="<backwards@theirs>",
                received_at=send.sent_at - timedelta(hours=2),
                kind=ReplyKind.INTEREST.value,
            ))
            session.flush()
            observations, _ = reply_observations(session)

        assert observations == [(pytest.approx(4.0, abs=0.1), False)]

    def test_the_daily_subgroups_match_the_rates_elsewhere(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The control chart must divide by the same denominator the rest of the
        screen does, or it will draw limits around a number no table shows."""
        from app.db.repositories import daily_outcomes, send_stats

        with app_db.session_scope() as session:
            self._wrote_to(session, "a@six.tn", hours_ago=2)
            self._wrote_to(session, "b@six.tn", hours_ago=2)
            days = daily_outcomes(session)
            stats = send_stats(session)

        assert sum(n for _, n, _, _ in days) == stats["contacted"]

    def test_it_narrows_with_the_filters(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.db.repositories import daily_outcomes, reply_observations

        with app_db.session_scope() as session:
            self._wrote_to(session, "initial@seven.tn", hours_ago=5)
            self._wrote_to(session, "chased@seven.tn", hours_ago=5, step=1)

            assert len(reply_observations(session)[0]) == 2
            assert len(reply_observations(session, step=0)[0]) == 1
            assert sum(n for _, n, _, _ in daily_outcomes(session, step=0)) == 1
