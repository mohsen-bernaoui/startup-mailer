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
from app.db.repositories import daily_activity, send_stats, variant_performance

#: Every key of the payload that carries a number narrowed by the filters. A new
#: one added here without wiring the filter through fails `test_every_number`.
NARROWED = ("sent_total", "replied", "bounced")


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
    def test_both_rates_are_over_the_filtered_sent_total(self, corpus) -> None:  # type: ignore[no-untyped-def]
        """`bounce_rate` used to be a windowed numerator over a lifetime
        denominator - a ratio of two different populations."""
        app_db, _ = corpus
        with app_db.session_scope() as session:
            for stats in (
                send_stats(session, days=None),
                send_stats(session, days=30),
                send_stats(session, days=None, step=0),
            ):
                total = stats["sent_total"]
                if not total:
                    continue
                assert stats["reply_rate"] == pytest.approx(stats["replied"] / total, abs=1e-4)
                assert stats["bounce_rate"] == pytest.approx(stats["bounced"] / total, abs=1e-4)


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
        from pathlib import Path

        app_db, _ = corpus
        with app_db.session_scope() as session:
            stats = send_stats(session)

        js = (
            Path(__file__).resolve().parent.parent
            / "app" / "web" / "static" / "app.js"
        ).read_text(encoding="utf-8")

        for key in ("sent_total", "replied", "reply_rate", "bounced", "bounce_rate",
                    "by_template", "by_day", "by_source", "variants", "daily"):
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
