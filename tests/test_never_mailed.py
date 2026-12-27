"""Addresses that must never receive a message, and the two ways that broke.

The blocklist table exists because there used to be two mechanisms that did not
agree, and the disagreement was invisible: an address looked selectable, counted
toward the selection, entered the queue and appeared in the list you approved -
then vanished at the moment of sending. You approved 400 and mailed 380.

That was fixed for the blacklist. It survived, unnoticed, in ``policy`` - which
refuses your own address and every ``noreply@``-style role address, and did so
only at delivery. These tests pin both, and pin that a template test can never
be addressed to anybody but you.
"""

from __future__ import annotations

from email.message import EmailMessage

import pytest

from app.campaigns import service
from app.campaigns.selection import resolve_selection
from app.db.models import Recipient, RecipientSource, SelectionMode, Source, Template
from app.sending import policy, selftest
from app.settings import get_settings

#: Two that must be mailed, and three that must not.
CORPUS = (
    "rh@acmetel.com.tn",
    "recrutement@sampleisp.tn",
    "tester@gmail.com",  # the sender's own address - GMAIL_USER in conftest
    "noreply@acme.tn",
    "postmaster@corp.tn",
)


@pytest.fixture
def loaded(app_db):  # type: ignore[no-untyped-def]
    with app_db.session_scope() as session:
        source = Source(filename="corpus.pdf", sha256="x", kind="pdf")
        session.add(source)
        session.flush()
        for email in CORPUS:
            local, domain = email.split("@")
            recipient = Recipient(
                email=email,
                source_id=source.id,
                domain=domain,
                local_part=local,
                quality="clean",
            )
            session.add(recipient)
            session.flush()
            session.add(
                RecipientSource(
                    recipient_id=recipient.id, source_id=source.id, quality="clean"
                )
            )
    return app_db


class TestSelectionOnlyKeepsWhatCanBeSent:
    def test_your_own_address_is_never_selected(self, loaded) -> None:  # type: ignore[no-untyped-def]
        """It is in the scraped list. The corpus came from public directories
        and one of them lists you, so this is not a hypothetical."""
        with loaded.session_scope() as session:
            campaign = service.create_campaign(session, "c")
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "corpus.pdf"}
            )
            kept, summary = resolve_selection(session, campaign)
            assert "tester@gmail.com" not in {r.email for r in kept}
            assert summary.own_address == 1

    def test_role_addresses_are_never_selected(self, loaded) -> None:  # type: ignore[no-untyped-def]
        with loaded.session_scope() as session:
            campaign = service.create_campaign(session, "c")
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "corpus.pdf"}
            )
            kept, summary = resolve_selection(session, campaign)
            assert {r.email for r in kept} == {"rh@acmetel.com.tn", "recrutement@sampleisp.tn"}
            assert summary.role_address == 2

    def test_the_count_you_approve_is_the_count_that_sends(self, loaded) -> None:  # type: ignore[no-untyped-def]
        """The property, stated directly: nothing the selection keeps may be
        refused later by the sender. This is what the blocklist table's own
        docstring promises, and it was only true of the blocklist."""
        settings = get_settings()
        with loaded.session_scope() as session:
            campaign = service.create_campaign(session, "c")
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "corpus.pdf"}
            )
            kept, summary = resolve_selection(session, campaign)
            refused = [
                r.email
                for r in kept
                if policy.is_blocked_address(r.email, settings.gmail_user)
            ]
            assert not refused, f"selected but the sender will refuse them: {refused}"
            assert summary.selected == len(kept)

    def test_every_skip_is_counted_rather_than_silent(self, loaded) -> None:  # type: ignore[no-untyped-def]
        """Five in the file, two mailable. The other three have to be
        explainable, or the number is one you have to go and investigate."""
        with loaded.session_scope() as session:
            campaign = service.create_campaign(session, "c")
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "corpus.pdf"}
            )
            _, summary = resolve_selection(session, campaign)
            accounted = (
                summary.selected
                + summary.already_contacted
                + summary.blacklisted
                + summary.suspect_skipped
                + summary.own_address
                + summary.role_address
                + summary.per_domain_trimmed
            )
            assert accounted == len(CORPUS)


class TestTheTestGoesToYouOnly:
    def test_a_template_test_is_addressed_to_the_operator(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Rendered against mock data and sent to REPLY_TO/GMAIL_USER. No
        recipient from the database is reachable from this path at all."""
        settings = get_settings()
        with app_db.session_scope() as session:
            template = session.execute(
                Template.__table__.select().where(Template.name == "en_initial")
            ).first()
            assert template is not None
            obj = session.get(Template, template.id)
            message, result = selftest.build_test_email(obj, settings)

        # Compared against the setting, not a literal: REPLY_TO wins over
        # GMAIL_USER, and hardcoding either would test the fixture rather than
        # the rule.
        assert message["To"] == settings.notification_recipient
        assert result.to == settings.notification_recipient
        assert message["Subject"].startswith("[TEST]")

    def test_a_test_never_reaches_an_address_in_the_list(self, loaded, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The strong form: send a test for every template and assert that no
        message was ever addressed to a recipient row."""
        sent: list[EmailMessage] = []

        class Capture:
            def __init__(self, settings) -> None: ...  # type: ignore[no-untyped-def]
            def send(self, message: EmailMessage) -> None: sent.append(message)
            def close(self) -> None: ...

        monkeypatch.setattr("app.sending.selftest.GmailSender", Capture)
        # The corpus holds the sender's own Gmail address, so replies go elsewhere here.
        monkeypatch.setenv("REPLY_TO", "me@replies.example")
        get_settings.cache_clear()
        settings = get_settings()
        with loaded.session_scope() as session:
            for template in session.execute(Template.__table__.select()).all():
                selftest.send_test(session, session.get(Template, template.id), settings)
            in_the_list = {
                r.email for r in session.execute(Recipient.__table__.select()).all()
            }

        assert sent, "no test was sent, so this proves nothing"
        addressed = {m["To"] for m in sent}
        assert addressed == {settings.notification_recipient}
        assert not (addressed & in_the_list), "a test was addressed to a real recipient"


class TestAHandPickedSuspectIsSent:
    """Picking one doubtful address by name is a review, and it was ignored.

    `add_selection` validates that the address exists and refuses one that does
    not, so the pick reported success - and then `resolve_selection` dropped it
    with every other suspect. The most deliberate act the product allows sent
    nothing.
    """

    @pytest.fixture
    def doubtful(self, app_db):  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            source = Source(filename="doubt.pdf", sha256="x", kind="pdf")
            session.add(source)
            session.flush()
            for email, quality in [("rh@acmetel.com.tn", "clean"), ("maybe@unsure.tn", "suspect")]:
                local, domain = email.split("@")
                recipient = Recipient(
                    email=email,
                    source_id=source.id,
                    domain=domain,
                    local_part=local,
                    quality=quality,
                )
                session.add(recipient)
                session.flush()
                session.add(
                    RecipientSource(
                        recipient_id=recipient.id, source_id=source.id, quality=quality
                    )
                )
        return app_db

    def test_picking_it_by_name_overrides_the_blanket_rule(self, doubtful) -> None:  # type: ignore[no-untyped-def]
        with doubtful.session_scope() as session:
            campaign = service.create_campaign(session, "c")
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_ONE, {"email": "maybe@unsure.tn"}
            )
            kept, summary = resolve_selection(session, campaign)
            assert [r.email for r in kept] == ["maybe@unsure.tn"]
            assert summary.suspect_chosen == 1
            assert summary.suspect_skipped == 0

    def test_the_whole_file_still_leaves_suspects_out(self, doubtful) -> None:  # type: ignore[no-untyped-def]
        """The default is unchanged: nobody has looked at them yet."""
        with doubtful.session_scope() as session:
            campaign = service.create_campaign(session, "c")
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": "doubt.pdf"}
            )
            kept, summary = resolve_selection(session, campaign)
            assert [r.email for r in kept] == ["rh@acmetel.com.tn"]
            assert summary.suspect_skipped == 1

    def test_picking_a_blocked_address_by_name_is_still_refused(self, doubtful) -> None:  # type: ignore[no-untyped-def]
        """Only the suspect gate yields to a hand-pick. Blocked means never, and
        no amount of deliberateness on this screen may overrule it."""
        from app import blocklist

        with doubtful.session_scope() as session:
            blocklist.add(session, "maybe@unsure.tn", reason="asked me not to")
            campaign = service.create_campaign(session, "c")
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_ONE, {"email": "maybe@unsure.tn"}
            )
            kept, summary = resolve_selection(session, campaign)
            assert kept == []
            assert summary.blacklisted == 1
            assert summary.suspect_chosen == 0
