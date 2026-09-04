"""Finding messages that were delivered but never written down.

Nothing inside the database can find these. The crash that caused them rolled
the whole transaction back atomically, so the database is left perfectly
self-consistent and simply *missing* a message - no orphan row, no mismatched
count, nothing to detect. The mailbox's Sent folder is the only record that the
message ever existed, which is why this reads it.
"""

from __future__ import annotations

import contextlib
import email
from email.message import Message

import pytest

from app.db.models import (
    Campaign,
    QueueEntry,
    QueueState,
    Recipient,
    RecipientStatus,
    Send,
    SendStatus,
)
from app.inbox.client import ImapError
from app.inbox.reconcile import reconcile
from app.settings import NOTIFICATION_HEADER, get_settings

SENT_FOLDER = "[Gmail]/Sent Mail"


def _sent_message(to: str, subject: str = "Application", *, notification: bool = False) -> Message:
    lines = [
        "From: Mohsen <tester@gmail.com>",
        f"To: {to}",
        f"Subject: {subject}",
        "Date: Thu, 03 Sep 2026 10:25:48 +0100",
    ]
    if notification:
        lines.append(f"{NOTIFICATION_HEADER}: 1")
    lines += ["", "body"]
    return email.message_from_string("\n".join(lines))


def _fake_sent_folder(monkeypatch, messages: list[Message]) -> None:  # type: ignore[no-untyped-def]
    class Connection:
        def select(self, *_a, **_k):  # type: ignore[no-untyped-def]
            return "OK", [b""]

    @contextlib.contextmanager
    def fake_mailbox(_settings, folder="INBOX"):  # type: ignore[no-untyped-def]
        yield Connection()

    monkeypatch.setattr("app.inbox.reconcile.mailbox", fake_mailbox)
    monkeypatch.setattr("app.inbox.reconcile.sent_folder", lambda _c: SENT_FOLDER)
    monkeypatch.setattr(
        "app.inbox.reconcile.search_since",
        lambda _c, _criteria, **_kw: [str(i).encode() for i in range(len(messages))],
    )
    monkeypatch.setattr(
        "app.inbox.reconcile.fetch", lambda _c, uid: messages[int(uid.decode())]
    )


@pytest.fixture
def contacted(app_db):  # type: ignore[no-untyped-def]
    """One person the campaign meant to mail, with a queue entry still pending.

    This is the shape the bug leaves behind: the message went out, and the
    database looks exactly as though it never did.
    """
    with app_db.session_scope() as session:
        campaign = Campaign(name="c", state="paused")
        session.add(campaign)
        session.flush()
        recipient = Recipient(
            email="rh@acmetel.com.tn",
            domain="acmetel.com.tn",
            local_part="rh",
            quality="clean",
            status=RecipientStatus.QUEUED.value,
        )
        session.add(recipient)
        session.flush()
        session.add(
            QueueEntry(campaign_id=campaign.id, recipient_id=recipient.id, position=0)
        )
        session.flush()
        return app_db


class TestDetect:
    def test_a_delivered_message_with_no_send_row_is_reported(self, contacted, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        _fake_sent_folder(monkeypatch, [_sent_message("rh@acmetel.com.tn")])
        with contacted.session_scope() as session:
            report = reconcile(session, get_settings())

        assert [u.email for u in report.unrecorded] == ["rh@acmetel.com.tn"]
        assert report.matched == 0
        assert report.applied is False

    def test_reporting_changes_nothing(self, contacted, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The default has to be safe: marking hundreds of people as contacted
        without being asked would be worse than the bug."""
        _fake_sent_folder(monkeypatch, [_sent_message("rh@acmetel.com.tn")])
        with contacted.session_scope() as session:
            reconcile(session, get_settings())
        with contacted.session_scope() as session:
            assert session.query(Send).count() == 0
            assert session.query(Recipient).one().status == RecipientStatus.QUEUED.value

    def test_an_already_recorded_message_is_matched(  # type: ignore[no-untyped-def]
        self, contacted, monkeypatch
    ) -> None:
        with contacted.session_scope() as session:
            recipient = session.query(Recipient).one()
            session.add(
                Send(recipient_id=recipient.id, step=0, status=SendStatus.SENT.value)
            )
        _fake_sent_folder(monkeypatch, [_sent_message("rh@acmetel.com.tn")])
        with contacted.session_scope() as session:
            report = reconcile(session, get_settings())
        assert report.unrecorded == []
        assert report.matched == 1

    def test_our_own_notifications_are_not_mistaken_for_sends(self, contacted, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Alerts live in Sent too, and they are addressed to us."""
        _fake_sent_folder(
            monkeypatch, [_sent_message("tester@gmail.com", notification=True)]
        )
        with contacted.session_scope() as session:
            report = reconcile(session, get_settings())
        assert report.scanned == 0
        assert report.unrecorded == []

    def test_mail_to_someone_not_in_the_list_is_ignored(self, contacted, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A self-test to a mock address, or ordinary mail from this account."""
        _fake_sent_folder(monkeypatch, [_sent_message("friend@example.com")])
        with contacted.session_scope() as session:
            report = reconcile(session, get_settings())
        assert report.not_a_recipient == 1
        assert report.unrecorded == []

    def test_a_broken_mailbox_is_reported_not_silent(self, contacted, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """"Nothing was lost" is the most dangerous wrong answer this can give,
        so a failure must never look like a clean result."""
        def explode(*_a, **_k):  # type: ignore[no-untyped-def]
            raise ImapError("cannot reach imap.gmail.com")

        monkeypatch.setattr("app.inbox.reconcile.mailbox", explode)
        with contacted.session_scope() as session:
            report = reconcile(session, get_settings())
        assert report.error
        assert "failed" in report.summary().lower()


class TestRepair:
    def test_apply_writes_the_row_that_arms_the_guard(self, contacted, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        _fake_sent_folder(monkeypatch, [_sent_message("rh@acmetel.com.tn")])
        with contacted.session_scope() as session:
            report = reconcile(session, get_settings(), apply=True)
        assert report.repaired == ["rh@acmetel.com.tn"]

        with contacted.session_scope() as session:
            send = session.query(Send).one()
            assert send.status == SendStatus.SENT.value
            assert "reconciled" in send.smtp_response
            # From the message's own Date header, not from today: a repair
            # stamped now would say the campaign ran on the day it was repaired.
            assert send.sent_at.date().isoformat() == "2026-09-03"

    def test_apply_also_stops_them_being_selected_again(self, contacted, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """`resolve_selection` filters on recipient status, so the send row
        alone would leave them in every future campaign."""
        _fake_sent_folder(monkeypatch, [_sent_message("rh@acmetel.com.tn")])
        with contacted.session_scope() as session:
            reconcile(session, get_settings(), apply=True)

        with contacted.session_scope() as session:
            assert session.query(Recipient).one().status == RecipientStatus.SENT.value
            entry = session.query(QueueEntry).one()
            # `skipped`, not `sent`: this campaign did not send it, and marking
            # it sent would make the campaign report more sends than it made.
            assert entry.state == QueueState.SKIPPED.value
            assert "already contacted" in entry.note

    def test_running_it_twice_writes_one_row(self, contacted, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        _fake_sent_folder(monkeypatch, [_sent_message("rh@acmetel.com.tn")])
        with contacted.session_scope() as session:
            reconcile(session, get_settings(), apply=True)
        with contacted.session_scope() as session:
            second = reconcile(session, get_settings(), apply=True)
            assert second.unrecorded == []
            assert second.matched == 1
        with contacted.session_scope() as session:
            assert session.query(Send).count() == 1
