"""Nothing goes out that you have not read.

Validation only ever proved a template *could* render. Nothing proved the result
was worth sending, and follow-ups were worse off than the initial mail: the
campaign preview renders step 0 only, so steps 1 and 2 were mailed to strangers
having been read by nobody.
"""

from __future__ import annotations

from email.message import EmailMessage

import pytest

from app.campaigns import service
from app.campaigns.service import templates_in_play, unapproved_templates
from app.db.models import Campaign, SelectionMode, Template
from app.sending import selftest
from app.sending.templates import approval_state, content_hash
from app.settings import NOTIFICATION_HEADER, get_settings


@pytest.fixture
def sent(monkeypatch):  # type: ignore[no-untyped-def]
    """Capture the test message instead of mailing it."""
    captured: list[EmailMessage] = []

    class FakeSender:
        def __init__(self, settings) -> None: ...  # type: ignore[no-untyped-def]
        def send(self, message: EmailMessage) -> None:
            captured.append(message)

        def close(self) -> None: ...

    monkeypatch.setattr("app.sending.selftest.GmailSender", FakeSender)
    return captured


def _template(session, name="en_initial"):  # type: ignore[no-untyped-def]
    return session.query(Template).filter(Template.name == name).one()


class TestApprovalState:
    def test_a_fresh_template_is_untested(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            assert approval_state(_template(session)) == "untested"

    def test_sending_makes_it_tested_not_approved(self, app_db, sent) -> None:  # type: ignore[no-untyped-def]
        """Two different facts: it reached you, and you say it is good."""
        with app_db.session_scope() as session:
            template = _template(session)
            selftest.send_test(session, template, get_settings())
            assert approval_state(template) == "tested"
            assert len(sent) == 1

    def test_approving_after_a_test_makes_it_usable(self, app_db, sent) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            template = _template(session)
            selftest.send_test(session, template, get_settings())
            selftest.approve(session, template)
            assert approval_state(template) == "approved"

    def test_approving_something_never_sent_is_refused(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with (
            app_db.session_scope() as session,
            pytest.raises(selftest.SelfTestError, match="send the template"),
        ):
            selftest.approve(session, _template(session))

    def test_editing_the_wording_revokes_approval(self, app_db, sent) -> None:  # type: ignore[no-untyped-def]
        """Approval is of specific words, not of a row."""
        with app_db.session_scope() as session:
            template = _template(session)
            selftest.send_test(session, template, get_settings())
            selftest.approve(session, template)
            template.body = template.body + "\nPS: one more thing."
            assert approval_state(template) == "stale"

    def test_renaming_does_not_revoke_approval(self, app_db, sent) -> None:  # type: ignore[no-untyped-def]
        """A rename changes no character of what a recipient reads. Revoking for
        it would train you to click past the warning."""
        with app_db.session_scope() as session:
            template = _template(session)
            selftest.send_test(session, template, get_settings())
            selftest.approve(session, template)
            template.name = "renamed"
            template.active = False
            assert approval_state(template) == "approved"

    def test_restoring_the_text_restores_approval(self, app_db, sent) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            template = _template(session)
            original = template.body
            selftest.send_test(session, template, get_settings())
            selftest.approve(session, template)
            template.body = "something else entirely"
            assert approval_state(template) == "stale"
            template.body = original
            assert approval_state(template) == "approved"

    def test_the_hash_ignores_everything_but_subject_and_body(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            template = _template(session)
            before = content_hash(template)
            template.variant, template.step, template.active = "z", 4, False
            assert content_hash(template) == before


class TestTheTestMessage:
    def test_it_is_addressed_to_you(self, app_db, sent) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            selftest.send_test(session, _template(session), get_settings())
        assert sent[0]["To"] == get_settings().notification_recipient

    def test_it_is_marked_so_the_reply_scanner_skips_it(self, app_db, sent) -> None:  # type: ignore[no-untyped-def]
        """It lands in the mailbox that scanner reads."""
        with app_db.session_scope() as session:
            selftest.send_test(session, _template(session), get_settings())
        assert sent[0][NOTIFICATION_HEADER] == "1"

    def test_the_subject_is_marked_as_a_test(self, app_db, sent) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            selftest.send_test(session, _template(session), get_settings())
        assert sent[0]["Subject"].startswith(selftest.SUBJECT_MARKER)

    def test_it_shows_both_renderings(self, app_db, sent) -> None:  # type: ignore[no-untyped-def]
        """A fifth of this corpus is on mailbox providers, where no company name
        can be derived - so the fallback wording is not an edge case."""
        with app_db.session_scope() as session:
            selftest.send_test(session, _template(session), get_settings())
        body = sent[0].get_body(preferencelist=("plain",)).get_content()
        assert selftest.MOCK_EMAIL in body
        assert selftest.MOCK_EMAIL_NO_COMPANY in body

    def test_a_template_that_cannot_render_is_reported_not_raised(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            template = _template(session)
            template.body = "Hello {{ nonsense }}"
            with pytest.raises(selftest.SelfTestError):
                selftest.send_test(session, template, get_settings())


class TestCampaignGate:
    def _campaign(self, session, *, dry_run=False, ab=False) -> Campaign:  # type: ignore[no-untyped-def]
        template = _template(session)
        campaign = service.create_campaign(session, "gate test", template.id)
        campaign.dry_run = dry_run
        campaign.ab_test = ab
        service.add_selection(
            session, campaign, SelectionMode.INCLUDE_FILTER, {"quality": ["clean"]}
        )
        return campaign

    def test_followups_are_counted_as_templates_in_play(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The reason this exists: follow-ups are chosen at send time, days after
        approval, so a campaign's real message set is wider than its one column."""
        with app_db.session_scope() as session:
            campaign = self._campaign(session)
            steps = [t.step for t in templates_in_play(session, campaign, get_settings())]
            assert steps == [0, 1, 2]

    def test_ab_test_pulls_in_every_initial_variant(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            campaign = self._campaign(session, ab=True)
            names = {t.name for t in templates_in_play(session, campaign, get_settings())}
            assert {"en_initial", "en_initial_b"} <= names

    def test_an_untested_followup_blocks_a_live_campaign(self, app_db, sent) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            campaign = self._campaign(session)
            initial = _template(session)
            selftest.send_test(session, initial, get_settings())
            selftest.approve(session, initial)

            problems = unapproved_templates(session, campaign, get_settings())
            assert problems, "an unread follow-up must block the campaign"
            assert all("follow-up" in p for p in problems)

    def test_approving_everything_clears_the_gate(self, app_db, sent) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            campaign = self._campaign(session)
            for template in templates_in_play(session, campaign, get_settings()):
                selftest.send_test(session, template, get_settings())
                selftest.approve(session, template)
            assert unapproved_templates(session, campaign, get_settings()) == []

    def test_a_dry_run_is_exempt(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """A dry run sends nothing, so there is nobody to protect from it."""
        with app_db.session_scope() as session:
            campaign = self._campaign(session, dry_run=True)
            check = service.check_approval(session, campaign, get_settings())
            assert not [p for p in check.problems if "sent to you" in p]

    def test_the_message_says_what_to_do(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            campaign = self._campaign(session)
            problems = unapproved_templates(session, campaign, get_settings())
            assert any("Message tab" in p for p in problems)
