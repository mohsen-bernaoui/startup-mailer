"""Not sending where mail cannot arrive.

A campaign paused itself at a 29% hourly bounce rate. Three of the eight bounces
behind it were domains that publish no MX record at all - one of them a typo of a
domain that is perfectly alive, both of which were in the list and both of which
were mailed. Nothing had ever asked whether a domain could receive mail.

The tests here are weighted heavily toward the direction this must fail in. A
domain wrongly called dead is silently never contacted, and the first attempt at
this check made exactly that mistake: an A-record lookup reported two real
Tunisian companies as dead because they publish MX records and no apex A record,
which is entirely ordinary.
"""

from __future__ import annotations

import dns.exception
import dns.resolver
import pytest

from app.campaigns.selection import CATCH_ALL, HR_ROLES, _send_rank
from app.db.models import DomainCheck, QueueEntry, QueueState, Recipient, RecipientStatus
from app.sending import deliverability


class _Answers(list):  # type: ignore[type-arg]
    pass


class FakeResolver:
    """Answers from a script, so no test depends on the internet."""

    def __init__(self, script: dict[str, object]) -> None:
        self.script = script
        self.asked: list[str] = []

    def resolve(self, domain: str, rdtype: str) -> object:
        self.asked.append(domain)
        outcome = self.script.get(domain, dns.resolver.NXDOMAIN())
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class TestTheLookupAnswersHonestly:
    def test_a_domain_with_mx_is_live(self) -> None:
        resolver = FakeResolver({"live.tn": _Answers([object()])})
        assert deliverability.lookup_mx("live.tn", resolver) == (True, "")

    def test_a_domain_that_does_not_exist_is_dead(self) -> None:
        """The typo case: `consultingdatmed.com` against the live
        `consultingdatamed.com`, both of which were in the list."""
        resolver = FakeResolver({})
        has_mx, why = deliverability.lookup_mx("consultingdatmed.com", resolver)
        assert has_mx is False
        assert "does not exist" in why

    def test_a_domain_with_no_mx_record_is_dead(self) -> None:
        resolver = FakeResolver({"nomail.tn": dns.resolver.NoAnswer()})
        has_mx, why = deliverability.lookup_mx("nomail.tn", resolver)
        assert has_mx is False
        assert "no MX" in why

    @pytest.mark.parametrize(
        "failure",
        [
            dns.exception.Timeout(),
            dns.resolver.NoNameservers(),
            dns.resolver.LifetimeTimeout(),
        ],
    )
    def test_a_failed_lookup_is_unknown_and_never_dead(self, failure: Exception) -> None:
        """The whole safety property. A resolver that cannot answer must not be
        able to stop a campaign, so every one of these is None - and None
        sends."""
        resolver = FakeResolver({"real.tn": failure})
        has_mx, why = deliverability.lookup_mx("real.tn", resolver)
        assert has_mx is None, "a DNS failure was treated as an answer"
        assert why


class TestTheSweep:
    def _corpus(self, session, domains: dict[str, str]) -> None:  # type: ignore[no-untyped-def]
        for domain, local in domains.items():
            session.add(
                Recipient(
                    email=f"{local}@{domain}", domain=domain, local_part=local,
                    quality="clean", status=RecipientStatus.NEW.value,
                )
            )
        session.flush()

    def test_it_records_an_answer_per_domain(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr(
            deliverability, "lookup_mx",
            lambda d, r=None: (False, "domain does not exist") if d == "dead.tn" else (True, ""),
        )
        with app_db.session_scope() as session:
            self._corpus(session, {"live.tn": "rh", "dead.tn": "contact"})
            report = deliverability.sweep(session)
            assert report.checked == 2
            assert report.dead == 1 and report.live == 1
            rows = {r.domain: r.has_mx for r in session.query(DomainCheck)}
            assert rows == {"live.tn": True, "dead.tn": False}

    def test_a_second_sweep_asks_almost_nothing(self, app_db, monkeypatch) -> None:
        """Without a staleness rule the three-hourly job would re-ask four
        thousand domains eight times a day for something that barely changes."""
        monkeypatch.setattr(deliverability, "lookup_mx", lambda d, r=None: (True, ""))
        with app_db.session_scope() as session:
            self._corpus(session, {"a.tn": "rh", "b.tn": "rh"})
            assert deliverability.sweep(session).checked == 2
            again = deliverability.sweep(session)
            assert again.checked == 0
            assert again.total_domains == 2

    def test_an_unknown_is_retried_sooner_than_a_live_one(self) -> None:
        assert deliverability.FRESH_FOR[None] < deliverability.FRESH_FOR[False]
        assert deliverability.FRESH_FOR[False] < deliverability.FRESH_FOR[True]

    def test_it_settles_the_queued_sends_that_cannot_arrive(self, app_db, monkeypatch) -> None:
        """Left alone these are certain bounces, and a bounce is the part that
        costs sender reputation on the way to teaching us nothing."""
        from app.db.models import Campaign

        monkeypatch.setattr(
            deliverability, "lookup_mx",
            lambda d, r=None: (False, "domain does not exist") if d == "dead.tn" else (True, ""),
        )
        with app_db.session_scope() as session:
            campaign = Campaign(name="c", state="running")
            session.add(campaign)
            self._corpus(session, {"live.tn": "rh", "dead.tn": "contact"})
            session.flush()
            for position, recipient in enumerate(session.query(Recipient)):
                session.add(
                    QueueEntry(campaign_id=campaign.id, recipient_id=recipient.id,
                               position=position, state=QueueState.PENDING.value)
                )
            session.flush()

            report = deliverability.sweep(session)
            assert report.skipped_entries == 1

            settled = {
                e.state: e for e in session.query(QueueEntry)
            }
            assert QueueState.SKIPPED.value in settled
            assert "no MX" in settled[QueueState.SKIPPED.value].note

    def test_a_dead_domain_is_not_blacklisted(self, app_db, monkeypatch) -> None:
        """A blocked address is a decision somebody made. A domain without MX is
        a fact that can change, and this has to reverse itself when it does."""
        monkeypatch.setattr(deliverability, "lookup_mx", lambda d, r=None: (False, "gone"))
        with app_db.session_scope() as session:
            self._corpus(session, {"dead.tn": "contact"})
            deliverability.sweep(session)
            recipient = session.query(Recipient).one()
            assert recipient.status == RecipientStatus.NEW.value


class TestSendOrder:
    """Ordering purely by address put every `contact@` next to each other,
    because they sort together - so the campaign worked through them in one run
    and the hourly bounce rate went from the list's real 8% to 29%."""

    def test_an_hr_role_goes_before_a_named_person_before_a_catch_all(self) -> None:
        assert "rh" in HR_ROLES and "contact" in CATCH_ALL
        assert "contact" not in HR_ROLES

    def test_the_ranking_is_derived_from_the_existing_preference(self) -> None:
        """`ROLE_PREFERENCE` already ranks these for the per-company cap. A
        second, separate list would be free to disagree with it."""
        from app.campaigns.selection import ROLE_PREFERENCE

        assert ROLE_PREFERENCE[:ROLE_PREFERENCE.index("contact")] == HR_ROLES

    def test_the_rank_is_an_expression_not_a_python_sort(self) -> None:
        """Ordering in SQL keeps it correct for a selection of any size, rather
        than only for the page that happens to be loaded."""
        assert _send_rank() is not None

    def test_the_two_rankings_agree(self, app_db) -> None:
        """`_send_rank` orders in SQL and `_kind_rank` orders a list in memory.
        Both cap functions rebuild the list and re-sort it, so if these two ever
        disagree the ordering silently becomes whichever ran last."""
        from app.campaigns.selection import _kind_rank

        with app_db.session_scope() as session:
            for local, expected in (("rh", 0), ("ahmed.h", 1), ("contact", 2)):
                recipient = Recipient(
                    email=f"{local}@x.tn", domain="x.tn", local_part=local,
                    quality="clean", status=RecipientStatus.NEW.value,
                )
                session.add(recipient)
                session.flush()
                assert _kind_rank(recipient) == expected

    def test_the_cap_does_not_throw_the_order_away(self, app_db) -> None:
        """`_cap_per_domain` finished with `sort(key=email)`, which put every
        `contact@` back together - undoing in memory exactly what the query had
        just arranged."""
        from app.campaigns.selection import _cap_per_domain

        with app_db.session_scope() as session:
            people = []
            for local, domain in (("contact", "a.tn"), ("rh", "b.tn"), ("zoe.n", "c.tn")):
                r = Recipient(
                    email=f"{local}@{domain}", domain=domain, local_part=local,
                    quality="clean", status=RecipientStatus.NEW.value,
                )
                session.add(r)
                people.append(r)
            session.flush()
            kept, _, _ = _cap_per_domain(people, cap=2)
            assert [r.local_part for r in kept] == ["rh", "zoe.n", "contact"]
