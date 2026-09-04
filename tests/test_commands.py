"""Pausing and stopping a campaign by replying to its notification.

The console is bound to loopback, so away from the machine the "campaign
started" email is the only thing that reaches you. Replying to it works now -
but only in the safe direction, and only when the reply can prove it answers a
message we actually sent.
"""

from __future__ import annotations

import contextlib
import email
from email.message import Message

import pytest

from app.db.models import Campaign, CampaignState, Event
from app.db.repositories import record_event
from app.inbox.client import ImapError
from app.inbox.commands import command_word, scan_commands
from app.settings import NOTIFICATION_HEADER, get_settings

OWN = "tester@gmail.com"
TOKEN = "<start.abc123xyz@gmail.com>"


def _reply(body: str, *, in_reply_to: str = TOKEN, sender: str = OWN,
           message_id: str = "<reply.1@mail.example>") -> Message:
    lines = [
        f"From: {sender}",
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
def running(app_db):  # type: ignore[no-untyped-def]
    """A running campaign whose start notification can be replied to."""
    with app_db.session_scope() as session:
        campaign = Campaign(name="JAGOS", state=CampaignState.RUNNING.value)
        session.add(campaign)
        session.flush()
        record_event(
            session,
            "notify.command_token",
            "start notification",
            payload={"campaign_id": campaign.id, "message_id": TOKEN},
        )
        session.flush()
    return app_db


def _events(session, kind: str) -> list[Event]:  # type: ignore[no-untyped-def]
    from sqlalchemy import select

    return list(session.execute(select(Event).where(Event.kind == kind)).scalars())


class TestTheCommandWorks:
    def test_pause_pauses_it(self, running, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        _fake_inbox(monkeypatch, [_reply("pause")])
        with running.session_scope() as session:
            report = scan_commands(session, get_settings())
            assert len(report.applied) == 1
            assert session.query(Campaign).one().state == CampaignState.PAUSED.value

    def test_stop_stops_it(self, running, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        _fake_inbox(monkeypatch, [_reply("Stop please")])
        with running.session_scope() as session:
            scan_commands(session, get_settings())
            assert session.query(Campaign).one().state == CampaignState.STOPPED.value

    def test_it_runs_once(self, running, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The mailbox is re-read every two minutes, so a command left sitting
        there must not be re-applied on every pass."""
        _fake_inbox(monkeypatch, [_reply("pause")])
        with running.session_scope() as session:
            assert len(scan_commands(session, get_settings()).applied) == 1
        with running.session_scope() as session:
            assert scan_commands(session, get_settings()).applied == []


class TestOnlyTheSafeDirection:
    @pytest.mark.parametrize("word", ["resume", "start", "approve", "send"])
    def test_anything_that_starts_sending_is_refused(self, running, monkeypatch, word) -> None:  # type: ignore[no-untyped-def]
        """The asymmetry is the security design: the worst a forged pause can do
        is stop your mail. A forged resume would put it back on the wire."""
        _fake_inbox(monkeypatch, [_reply(word)])
        with running.session_scope() as session:
            report = scan_commands(session, get_settings())
            assert report.applied == []
            assert len(report.refused) == 1
            assert "console" in report.refused[0]["reason"]
            assert session.query(Campaign).one().state == CampaignState.RUNNING.value


class TestItMustProveItAnswersOurMessage:
    def test_a_reply_to_nothing_is_refused(self, running, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        _fake_inbox(monkeypatch, [_reply("pause", in_reply_to="")])
        with running.session_scope() as session:
            report = scan_commands(session, get_settings())
            assert report.applied == []
            assert session.query(Campaign).one().state == CampaignState.RUNNING.value

    def test_a_wrong_message_id_is_refused(self, running, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A forger would have to guess make_msgid's random token, not merely
        spoof a From header."""
        _fake_inbox(monkeypatch, [_reply("pause", in_reply_to="<guessed@evil.example>")])
        with running.session_scope() as session:
            report = scan_commands(session, get_settings())
            assert len(report.refused) == 1
            assert session.query(Campaign).one().state == CampaignState.RUNNING.value

    def test_mail_from_anyone_else_is_not_even_read(self, running, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        _fake_inbox(monkeypatch, [_reply("pause", sender="stranger@example.com")])
        with running.session_scope() as session:
            report = scan_commands(session, get_settings())
            assert report.scanned == 0
            assert session.query(Campaign).one().state == CampaignState.RUNNING.value

    def test_a_refusal_is_recorded(self, running, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A command that quietly does nothing is indistinguishable from one
        that was never delivered - and this is used from a phone."""
        _fake_inbox(monkeypatch, [_reply("pause", in_reply_to="<nope@evil.example>")])
        with running.session_scope() as session:
            scan_commands(session, get_settings())
            assert len(_events(session, "command.refused")) == 1


class TestItCannotBeConfusedWithACompanyReply:
    def test_our_own_quoted_notification_is_not_a_command(self, running, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Our notification says "Reply 'pause' or 'stop'", and every reply
        quotes it. Reading the whole body would make every reply a command."""
        quoted = "\n".join([
            "Thanks, looks good.",
            "",
            "On Fri, 4 Sep 2026, Mailer wrote:",
            "> Campaign #1 started - 559 recipients.",
            "> Reply 'pause' or 'stop' to this message to control it.",
        ])
        _fake_inbox(monkeypatch, [_reply(quoted)])
        with running.session_scope() as session:
            report = scan_commands(session, get_settings())
            assert report.applied == []
            assert session.query(Campaign).one().state == CampaignState.RUNNING.value

    def test_our_own_outgoing_notification_is_skipped(self, running, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        alert = _reply("pause")
        alert[NOTIFICATION_HEADER] = "1"
        _fake_inbox(monkeypatch, [alert])
        with running.session_scope() as session:
            assert scan_commands(session, get_settings()).scanned == 0

    def test_a_broken_mailbox_changes_nothing(self, running, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        def explode(*_a, **_k):  # type: ignore[no-untyped-def]
            raise ImapError("cannot reach imap.gmail.com")

        monkeypatch.setattr("app.inbox.commands.mailbox", explode)
        with running.session_scope() as session:
            assert scan_commands(session, get_settings()).error
            assert session.query(Campaign).one().state == CampaignState.RUNNING.value


class TestCommandWord:
    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ("pause", "pause"),
            ("  Pause. ", "pause"),
            ("STOP", "stop"),
            ("stop it now please", "stop"),
            ("yes please carry on", "yes"),
            ("", ""),
            ("> pause", ""),
        ],
    )
    def test_it_reads_the_first_word_you_typed(self, body: str, expected: str) -> None:
        assert command_word(body) == expected


class TestNothingToReplyTo:
    def test_no_token_means_no_scan(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Before any campaign has started there is nothing to answer, so the
        mailbox is not even opened."""
        def explode(*_a, **_k):  # type: ignore[no-untyped-def]
            raise AssertionError("the mailbox should not have been opened")

        monkeypatch.setattr("app.inbox.commands.mailbox", explode)
        with app_db.session_scope() as session:
            assert scan_commands(session, get_settings()).scanned == 0
