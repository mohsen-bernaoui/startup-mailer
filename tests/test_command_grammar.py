"""Asking the mailer things from a phone.

The console is bound to loopback, so away from the machine the only channel is
mail. `pause` and `stop` worked; nothing else did, and nothing ever answered -
a refused command wrote an event nobody reads, which on a channel whose whole
point is that you are away from the screen is indistinguishable from the message
never arriving.

The last two classes are the security of it. `From` is trivially forged, and
until now it was the only thing standing between a stranger and your campaigns.
"""

from __future__ import annotations

import contextlib
import email
from datetime import datetime, timedelta
from email.message import Message

import pytest

from app.db.models import Campaign, CampaignState, Event
from app.db.repositories import record_event
from app.inbox.commands import TOKEN_LIFETIME, scan_commands
from app.settings import get_settings

OWN = "tester@gmail.com"
TOKEN = "<start.abc123xyz@gmail.com>"


def _reply(body: str, *, in_reply_to: str = TOKEN,
           message_id: str = "<reply.1@mail.example>") -> Message:
    lines = [
        f"From: {OWN}",
        f"To: {OWN}",
        "Subject: Re: [mailer] Campaign #1 started",
        f"Message-ID: {message_id}",
    ]
    if in_reply_to:
        lines.append(f"In-Reply-To: {in_reply_to}")
    lines += ["", body]
    return email.message_from_string("\n".join(lines))


def _fake_inbox(monkeypatch, messages: list[Message]) -> None:  # type: ignore[no-untyped-def]
    @contextlib.contextmanager
    def fake_mailbox(_settings, folder="INBOX"):  # type: ignore[no-untyped-def]
        yield object()

    monkeypatch.setattr("app.inbox.commands.mailbox", fake_mailbox)
    monkeypatch.setattr(
        "app.inbox.commands.search_since",
        lambda _c, _criteria, **_kw: [str(i).encode() for i in range(len(messages))],
    )
    monkeypatch.setattr(
        "app.inbox.commands.fetch", lambda _c, uid: messages[int(uid.decode())]
    )


@pytest.fixture
def outbox(monkeypatch):  # type: ignore[no-untyped-def]
    """Capture the answers rather than mailing them."""
    captured: list = []

    def fake_send(settings, answer, *, to_message):  # type: ignore[no-untyped-def]
        captured.append((answer, to_message))
        return True

    monkeypatch.setattr("app.inbox.commands.send_reply", fake_send)
    return captured


@pytest.fixture
def running(app_db):  # type: ignore[no-untyped-def]
    with app_db.session_scope() as session:
        campaign = Campaign(name="JAGOS", state=CampaignState.RUNNING.value)
        session.add(campaign)
        session.flush()
        record_event(
            session, "notify.command_token", "start notification",
            payload={"campaign_id": campaign.id, "message_id": TOKEN},
        )
        session.flush()
    return app_db


class TestItAnswersYou:
    def test_stats_answers_with_every_campaign(self, running, monkeypatch, outbox) -> None:  # type: ignore[no-untyped-def]
        _fake_inbox(monkeypatch, [_reply("stats")])
        with running.session_scope() as session:
            report = scan_commands(session, get_settings())
        assert len(outbox) == 1 and report.answered
        assert "JAGOS" in outbox[0][0].text

    def test_a_campaign_name_answers_with_that_campaign(self, running, monkeypatch, outbox) -> None:  # type: ignore[no-untyped-def]
        """Say the name, get its stats - with no command word at all."""
        _fake_inbox(monkeypatch, [_reply("JAGOS")])
        with running.session_scope() as session:
            scan_commands(session, get_settings())
        assert outbox and outbox[0][0].subject.startswith("JAGOS")

    def test_an_unknown_name_says_which_names_exist(self, running, monkeypatch, outbox) -> None:  # type: ignore[no-untyped-def]
        """A refusal that does not say what would have worked is a dead end."""
        _fake_inbox(monkeypatch, [_reply("Jagoz")])
        with running.session_scope() as session:
            scan_commands(session, get_settings())
        assert outbox and "JAGOS" in outbox[0][0].text

    def test_help_lists_the_commands(self, running, monkeypatch, outbox) -> None:  # type: ignore[no-untyped-def]
        _fake_inbox(monkeypatch, [_reply("help")])
        with running.session_scope() as session:
            scan_commands(session, get_settings())
        assert outbox and "stats" in outbox[0][0].text and "pause" in outbox[0][0].text

    def test_a_refusal_reaches_the_person_who_asked(self, running, monkeypatch, outbox) -> None:  # type: ignore[no-untyped-def]
        _fake_inbox(monkeypatch, [_reply("resume")])
        with running.session_scope() as session:
            report = scan_commands(session, get_settings())
        assert len(report.refused) == 1
        assert outbox and "console" in outbox[0][0].text

    def test_politeness_is_not_a_campaign_name(self, running, monkeypatch, outbox) -> None:  # type: ignore[no-untyped-def]
        """"Stop please" is how people write. The words after the command are a
        name only when they are one; otherwise the thread says which campaign."""
        _fake_inbox(monkeypatch, [_reply("Stop please")])
        with running.session_scope() as session:
            scan_commands(session, get_settings())
            assert session.query(Campaign).one().state == CampaignState.STOPPED.value

    def test_the_answer_goes_into_the_same_thread(self, running, monkeypatch, outbox) -> None:  # type: ignore[no-untyped-def]
        """A new email at the top of the inbox is not an answer to a question."""
        _fake_inbox(monkeypatch, [_reply("stats")])
        with running.session_scope() as session:
            scan_commands(session, get_settings())
        assert outbox[0][1].get("Message-ID") == "<reply.1@mail.example>"

    def test_answering_counts_as_handled(self, running, monkeypatch, outbox) -> None:  # type: ignore[no-untyped-def]
        """The mailbox is re-read every two minutes. Without this, `stats` is
        answered again on every pass, for ever."""
        _fake_inbox(monkeypatch, [_reply("stats")])
        with running.session_scope() as session:
            scan_commands(session, get_settings())
            scan_commands(session, get_settings())
        assert len(outbox) == 1, "the same question was answered twice"

    def test_an_empty_reply_says_nothing(self, running, monkeypatch, outbox) -> None:  # type: ignore[no-untyped-def]
        """Not every reply to yourself is a question."""
        _fake_inbox(monkeypatch, [_reply("")])
        with running.session_scope() as session:
            scan_commands(session, get_settings())
        assert outbox == []


class TestOnlyMailThatCameFromYou:
    def _stamped(self, body: str, *headers: str) -> Message:
        message = _reply(body)
        for header in headers:
            message["Authentication-Results"] = header
        return message

    def test_a_failed_check_from_our_own_server_is_refused(
        self, running, monkeypatch, outbox
    ) -> None:  # type: ignore[no-untyped-def]
        _fake_inbox(monkeypatch, [self._stamped(
            "stop", "mx.google.com; spf=fail smtp.mailfrom=gmail.com; dkim=fail")])
        with running.session_scope() as session:
            scan_commands(session, get_settings())
            assert session.query(Campaign).one().state == CampaignState.RUNNING.value

    def test_no_header_at_all_is_accepted(self, running, monkeypatch, outbox) -> None:  # type: ignore[no-untyped-def]
        """Verified against the live mailbox before it was written: Gmail adds no
        authentication headers to mail you send yourself. Requiring a pass would
        refuse every genuine command, and absence is itself the evidence - a
        message from outside cannot avoid being stamped on the way in."""
        _fake_inbox(monkeypatch, [_reply("stop")])
        with running.session_scope() as session:
            scan_commands(session, get_settings())
            assert session.query(Campaign).one().state == CampaignState.STOPPED.value

    def test_a_header_the_sender_wrote_cannot_launder_a_failure(
        self, running, monkeypatch, outbox
    ) -> None:  # type: ignore[no-untyped-def]
        """Only our own receiving server's verdict counts. Reading the wrong
        Authentication-Results is the usual way this check is got wrong."""
        _fake_inbox(monkeypatch, [self._stamped(
            "stop",
            "mx.google.com; dkim=fail header.i=@gmail.com",
            "attacker.example; dkim=pass; spf=pass; dmarc=pass",
        )])
        with running.session_scope() as session:
            scan_commands(session, get_settings())
            assert session.query(Campaign).one().state == CampaignState.RUNNING.value

    def test_a_pass_from_our_server_is_fine(self, running, monkeypatch, outbox) -> None:  # type: ignore[no-untyped-def]
        _fake_inbox(monkeypatch, [self._stamped(
            "stop", "mx.google.com; spf=pass; dkim=pass; dmarc=pass")])
        with running.session_scope() as session:
            scan_commands(session, get_settings())
            assert session.query(Campaign).one().state == CampaignState.STOPPED.value


class TestAThreadStopsBeingAKey:
    def test_a_token_past_its_lifetime_no_longer_works(
        self, app_db, monkeypatch, outbox
    ) -> None:  # type: ignore[no-untyped-def]
        """Every token ever issued used to work for ever, which makes an old
        thread a permanent key to your campaigns."""
        with app_db.session_scope() as session:
            campaign = Campaign(name="JAGOS", state=CampaignState.RUNNING.value)
            session.add(campaign)
            session.flush()
            session.add(Event(
                kind="notify.command_token", message="old",
                payload={"campaign_id": campaign.id, "message_id": TOKEN},
                ts=datetime.now() - TOKEN_LIFETIME - timedelta(days=1),
            ))
            session.flush()

        _fake_inbox(monkeypatch, [_reply("stop")])
        with app_db.session_scope() as session:
            scan_commands(session, get_settings())
            assert session.query(Campaign).one().state == CampaignState.RUNNING.value


class TestTheControlThread:
    """A token bound to no campaign, so a question that is not about one has
    somewhere to be asked from."""

    @pytest.fixture
    def control(self, app_db):  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            session.add(Campaign(name="JAGOS", state=CampaignState.DRAFT.value))
            record_event(
                session, "notify.command_token", "control thread",
                payload={"campaign_id": None, "message_id": TOKEN},
            )
            session.flush()
        return app_db

    def test_stats_works_from_it(self, control, monkeypatch, outbox) -> None:  # type: ignore[no-untyped-def]
        _fake_inbox(monkeypatch, [_reply("stats")])
        with control.session_scope() as session:
            scan_commands(session, get_settings())
        assert outbox and "JAGOS" in outbox[0][0].text

    def test_pause_from_it_with_nothing_running_is_refused(
        self, control, monkeypatch, outbox
    ) -> None:  # type: ignore[no-untyped-def]
        """It names no campaign and none is running, so there is nothing to act
        on - and saying so beats guessing."""
        _fake_inbox(monkeypatch, [_reply("pause")])
        with control.session_scope() as session:
            scan_commands(session, get_settings())
            assert session.query(Campaign).one().state == CampaignState.DRAFT.value
        assert outbox and "which one" in outbox[0][0].text

    def test_pause_from_it_with_a_name_works(self, control, monkeypatch, outbox) -> None:  # type: ignore[no-untyped-def]
        with control.session_scope() as session:
            session.query(Campaign).one().state = CampaignState.RUNNING.value
        _fake_inbox(monkeypatch, [_reply("pause JAGOS")])
        with control.session_scope() as session:
            scan_commands(session, get_settings())
            assert session.query(Campaign).one().state == CampaignState.PAUSED.value
