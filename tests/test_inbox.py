"""Bounce and reply parsing.

Every fixture here is one the previous implementation got wrong. They are kept
verbatim because the failures were not edge cases: the parser could not read the
machine-readable half of *any* bounce, and the opt-out matcher blocked a company
for inviting you to their office.
"""

from __future__ import annotations

import contextlib
import email
from email.message import Message

import pytest
from sqlalchemy import select

from app.db.models import Event, Recipient, RecipientStatus, Send, SendStatus
from app.inbox.bounces import failed_recipient
from app.inbox.client import ImapError, body_text, is_own_mail
from app.inbox.replies import is_auto_reply, is_opt_out, opt_out_phrase, scan_replies
from app.settings import NOTIFICATION_HEADER, Settings, get_settings

OWN = "owner@gmail.com"
DEAD = "rh@deadcompany.tn"


def dsn(human: str, status: str = "5.1.1", final_recipient: str = DEAD) -> Message:
    """A multipart/report bounce shaped the way real MTAs send them."""
    return email.message_from_bytes(
        f"""From: Mail Delivery System <MAILER-DAEMON@mx.example.net>
To: {OWN}
Subject: Undelivered Mail Returned to Sender
Content-Type: multipart/report; report-type=delivery-status; boundary="B1"

--B1
Content-Type: text/plain; charset=UTF-8

{human}

--B1
Content-Type: message/delivery-status

Reporting-MTA: dns; mx.example.net

Final-Recipient: rfc822; {final_recipient}
Action: failed
Status: {status}

--B1--
""".encode()
    )


class TestBodyText:
    def test_reads_the_delivery_status_part(self) -> None:
        """The whole bounce verdict lives in headers with empty bodies, so
        reading that part as a body captured nothing at all."""
        text = body_text(dsn("Address not found"))
        assert "Final-Recipient" in text
        assert "Status: 5.1.1" in text

    def test_still_reads_the_human_part(self) -> None:
        assert "Address not found" in body_text(dsn("Address not found"))

    def test_skips_attachments(self) -> None:
        message = email.message_from_bytes(
            b"""Content-Type: multipart/mixed; boundary="X"

--X
Content-Type: text/plain

hello
--X
Content-Type: application/pdf
Content-Disposition: attachment; filename="cv.pdf"

%PDF-binary-noise
--X--
"""
        )
        text = body_text(message)
        assert "hello" in text
        assert "PDF-binary-noise" not in text


class TestFailedRecipient:
    @pytest.mark.parametrize(
        ("name", "human"),
        [
            (
                "english gmail",
                "Address not found\n\nYour message wasn't delivered to "
                f"{DEAD} because the address couldn't be found.",
            ),
            (
                "french postfix",
                f"Votre message n'a pas pu etre remis a {DEAD} : "
                "l'adresse n'existe pas sur ce serveur.",
            ),
            (
                "terse postfix",
                f"<{DEAD}>: host mx.deadcompany.tn said: 550 5.1.1 Recipient not found",
            ),
            (
                "our own address mentioned first",
                f"The original message from {OWN} could not be delivered to {DEAD}.",
            ),
        ],
    )
    def test_hard_bounces_are_recognised_whatever_the_wording(
        self, name: str, human: str
    ) -> None:
        """``Status: 5.1.1`` decides this, not English prose.

        Three of these four used to be classified non-permanent and left in
        rotation, because the status code was unreadable and the wording did not
        match the English hint list.
        """
        result = failed_recipient(dsn(human), OWN)
        assert result is not None
        address, permanent = result
        assert address == DEAD, name
        assert permanent is True, name

    def test_soft_bounces_stay_in_rotation(self) -> None:
        result = failed_recipient(dsn("Mailbox full", status="4.2.2"), OWN)
        assert result == (DEAD, False)

    def test_never_reports_our_own_address_as_the_failure(self) -> None:
        """With no Final-Recipient the parser falls back to scraping prose, and
        that must not pick the sender."""
        message = email.message_from_bytes(
            f"""From: MAILER-DAEMON@mx.example.net
To: {OWN}
Subject: failure notice
Content-Type: text/plain

Sorry, we could not deliver your message from {OWN} to {DEAD}.
""".encode()
        )
        result = failed_recipient(message, OWN)
        assert result is not None
        assert result[0] == DEAD

    def test_returns_none_when_there_is_no_address(self) -> None:
        message = email.message_from_bytes(
            b"From: MAILER-DAEMON\nContent-Type: text/plain\n\nsomething went wrong\n"
        )
        assert failed_recipient(message, OWN) is None


class TestOptOut:
    @pytest.mark.parametrize(
        "text",
        [
            "Hello, please stop by our office next week to discuss.",
            "Thanks. We have no openings, but do stop back in the new year.",
            "We will stop the recruitment freeze in March - write to me then.",
            "Bonjour, merci. Nous n'avons pas de poste actuellement.",
            "No openings right now, but keep in touch.",
            "Thanks for your message, we will review your CV.",
        ],
    )
    def test_friendly_replies_are_never_treated_as_opt_outs(self, text: str) -> None:
        """The regression that mattered most: a company inviting you in used to
        be blocked permanently and silently."""
        assert not is_opt_out(text), text

    @pytest.mark.parametrize(
        "text",
        [
            "no",
            "Non.",
            "Please unsubscribe me from this list.",
            "remove me from your list",
            "Do not contact me again.",
            "stop emailing me",
            "Merci de ne plus me contacter.",
            "Veuillez me désabonner.",
        ],
    )
    def test_real_opt_outs_are_caught(self, text: str) -> None:
        assert is_opt_out(text), text

    def test_the_matched_phrase_is_reported(self) -> None:
        assert opt_out_phrase("Please unsubscribe me").lower() == "unsubscribe"

    def test_our_own_footer_quoted_back_is_not_an_opt_out(self) -> None:
        """Our template ends with an opt-out sentence; a reply that quotes it
        must not count as one."""
        reply = (
            "Thanks for getting in touch, we would like to meet.\n"
            "\n"
            "On Mon, 1 Sep 2026, Mohsen wrote:\n"
            "> If you would rather not hear from me again, just reply with \"no\"\n"
            "> and I will not write again.\n"
        )
        assert not is_opt_out(reply)


class TestAutoReply:
    @pytest.mark.parametrize(
        ("subject", "headers", "text"),
        [
            ("Out of Office", {}, "I am away until Monday."),
            ("Re: Application", {"auto-submitted": "auto-replied"}, "away"),
            ("Re: Application", {"precedence": "bulk"}, "away"),
            ("Réponse automatique", {}, "Absence du bureau"),
        ],
    )
    def test_detects_vacation_responders(
        self, subject: str, headers: dict[str, str], text: str
    ) -> None:
        assert is_auto_reply(subject, headers, text)

    def test_a_real_reply_is_not_an_auto_reply(self) -> None:
        assert not is_auto_reply(
            "Re: Application", {}, "Thanks, can you come in on Thursday?"
        )


class TestOwnMail:
    """The ``email`` notification backend delivers into the very mailbox these
    scanners read.  Without a way to recognise our own alerts, every scan walks
    them - and a bounce alert quotes the address that bounced, so the bounce
    scanner could retire a recipient on the strength of our own message about it.
    """

    def _settings(self) -> Settings:
        return Settings(
            gmail_user="me@gmail.com",
            reply_to="me@gmail.com",
            database_url="sqlite:///./test.db",
            notify_backend="none",
        )

    def test_a_notification_is_recognised_by_its_header(self) -> None:
        message = email.message_from_string(
            f"From: someone@else.tn\n{NOTIFICATION_HEADER}: 1\n\nbody\n"
        )
        assert is_own_mail(message, self._settings())

    def test_mail_from_our_own_address_is_recognised(self) -> None:
        """Covers anything sent before the header existed."""
        message = email.message_from_string("From: Me <me@gmail.com>\n\nbody\n")
        assert is_own_mail(message, self._settings())

    def test_a_real_reply_is_not_our_own_mail(self) -> None:
        message = email.message_from_string("From: rh@acmetel.com.tn\n\nInterested\n")
        assert not is_own_mail(message, self._settings())

    def test_an_empty_sender_is_not_ours(self) -> None:
        assert not is_own_mail(email.message_from_string("\nbody\n"), self._settings())


# --- a mailbox that is not Gmail -------------------------------------------
#
# The scan itself had no test at all, which is how it came to be unobservable:
# every existing test here parses a message in isolation and never runs a pass.


def _message(sender: str, subject: str, body: str) -> Message:
    """A plain reply, built from lines so no escape has to survive an edit."""
    lines = [f"From: {sender}", f"To: {OWN}", f"Subject: {subject}", "", body]
    return email.message_from_string("\n".join(lines))


def _fake_mailbox(monkeypatch, messages: list[Message]) -> None:  # type: ignore[no-untyped-def]
    @contextlib.contextmanager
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


def _contacted(app_db, address: str) -> int:  # type: ignore[no-untyped-def]
    """A recipient we have actually written to - the join scan_replies needs."""
    with app_db.session_scope() as session:
        local, domain = address.split("@")
        recipient = Recipient(
            email=address, domain=domain, local_part=local,
            quality="clean", status=RecipientStatus.SENT.value,
        )
        session.add(recipient)
        session.flush()
        session.add(
            Send(recipient_id=recipient.id, step=0, status=SendStatus.SENT.value)
        )
        session.flush()
        return recipient.id


def _events(session, kind: str) -> list[Event]:  # type: ignore[no-untyped-def]
    return list(
        session.execute(select(Event).where(Event.kind == kind).order_by(Event.id)).scalars()
    )


class TestTheScanIsObservable:
    """A real reply from `jane.doe@samplecorp.com` did not register, and nothing
    in the product could say why.

    `scan_replies` recorded an event only when it *found* something, so a scan
    that ran and matched nothing wrote nothing at all; a message discarded as an
    auto-reply bumped a counter thrown away with the report; and the dashboard's
    `last_inbox_scan` read `last_event("reply.received")` - the last reply
    *found*, not the last scan *run* - so with no replies ever matched it
    reported the inbox as never scanned while the job ran every fifteen minutes.
    """

    def test_a_scan_that_finds_nothing_still_records_that_it_ran(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        _fake_mailbox(monkeypatch, [])
        with app_db.session_scope() as session:
            report = scan_replies(session, get_settings())
            assert report.replies == []
            events = _events(session, "inbox.scanned")
            assert len(events) == 1, "a silent scan is indistinguishable from no scan"
            assert "0 message(s) read" in events[0].message

    def test_a_failed_scan_is_recorded_not_only_logged(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Not reaching the mailbox is the likeliest reason a reply never
        registered, and it used to return without a trace."""
        def explode(*_args, **_kwargs):  # type: ignore[no-untyped-def]
            raise ImapError("cannot reach imap.gmail.com")

        monkeypatch.setattr("app.inbox.replies.mailbox", explode)
        with app_db.session_scope() as session:
            report = scan_replies(session, get_settings())
            assert report.error
            events = _events(session, "inbox.scanned")
            assert len(events) == 1
            assert events[0].level == "high"
            assert "failed" in events[0].message.lower()

    def test_a_discard_names_the_address_and_the_phrase(  # type: ignore[no-untyped-def]
        self, app_db, monkeypatch
    ) -> None:
        """The case that cannot be debugged otherwise: a genuine reply thrown
        away as an out-of-office, with only a counter to show for it."""
        recipient = _contacted(app_db, "rh@acmetel.com.tn")
        _fake_mailbox(monkeypatch, [
            _message("rh@acmetel.com.tn", "Re: application", "I am out of office until Monday."),
        ])
        with app_db.session_scope() as session:
            report = scan_replies(session, get_settings())
            assert report.auto_replies == 1
            assert report.discarded == [
                {"email": "rh@acmetel.com.tn", "reason": 'the phrase "out of office"'}
            ]
            discarded = _events(session, "reply.discarded")
            assert len(discarded) == 1
            assert "rh@acmetel.com.tn" in discarded[0].message
            assert "out of office" in discarded[0].message
            assert session.get(Recipient, recipient).status == RecipientStatus.SENT.value

    def test_a_sender_never_written_to_is_recorded(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Occasionally somebody answers from a different address than the one
        written to, which is unanswerable unless it is written down."""
        _contacted(app_db, "rh@acmetel.com.tn")
        _fake_mailbox(monkeypatch, [
            _message("someone.else@acmetel.com.tn", "Re: application", "Thanks, interested."),
        ])
        with app_db.session_scope() as session:
            report = scan_replies(session, get_settings())
            assert report.unmatched == ["someone.else@acmetel.com.tn"]
            assert report.replies == []

    def test_a_real_reply_still_registers(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The behaviour all of the above must not have broken."""
        recipient = _contacted(app_db, "rh@acmetel.com.tn")
        _fake_mailbox(monkeypatch, [
            _message("rh@acmetel.com.tn", "Re: application", "Yes, let us talk next week."),
        ])
        with app_db.session_scope() as session:
            report = scan_replies(session, get_settings())
            assert report.replies == ["rh@acmetel.com.tn"]
            assert session.get(Recipient, recipient).status == RecipientStatus.REPLIED.value


class TestEveryReplyIsAnnounced:
    """A company answered and nothing said so.

    `report.replies` is the only list the maintenance loop notifies on, and two
    separate things kept an address out of it: the automatic branch returned
    before reaching it, and the append itself sat inside `if status != replied`.
    So an out-of-office was silent, an application acknowledgement was silent,
    and a company that had already answered once could never reach you again.

    What a reply *says* still decides whether the company is chased. It no longer
    decides whether you are told.
    """

    def test_an_automatic_reply_is_announced(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The sampleapps case: an application acknowledgement carrying
        `Auto-Submitted`, stored and never mentioned."""
        _contacted(app_db, "job@sampleapps.com")
        message = _message(
            "job@sampleapps.com", "Re: Candidature", "Nous avons bien recu votre candidature."
        )
        message["Auto-Submitted"] = "auto-replied"
        _fake_mailbox(monkeypatch, [message])
        with app_db.session_scope() as session:
            report = scan_replies(session, get_settings())
            assert report.replies == ["job@sampleapps.com"]
            assert report.auto_replies == 1

    def test_but_it_still_does_not_stop_the_follow_ups(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A robot confirming receipt is worth hearing about and is not a reason
        to stop writing. Announcing it must not quietly close the application."""
        recipient = _contacted(app_db, "job@sampleapps.com")
        message = _message("job@sampleapps.com", "Re: Candidature", "Bien recu.")
        message["Auto-Submitted"] = "auto-replied"
        _fake_mailbox(monkeypatch, [message])
        with app_db.session_scope() as session:
            scan_replies(session, get_settings())
            assert session.get(Recipient, recipient).status == RecipientStatus.SENT.value

    def test_a_second_reply_from_the_same_company_is_announced_again(  # type: ignore[no-untyped-def]
        self, app_db, monkeypatch
    ) -> None:
        """The answer that finally names a date arrives *after* the one that got
        the company marked `replied`, and used to be stored in silence."""
        _contacted(app_db, "rh@acmetel.com.tn")
        first = _message("rh@acmetel.com.tn", "Re: application", "Thanks, we will look.")
        second = _message("rh@acmetel.com.tn", "Re: application", "Are you free Tuesday?")
        second["Date"] = "Tue, 8 Sep 2026 09:00:00 +0100"

        _fake_mailbox(monkeypatch, [first])
        with app_db.session_scope() as session:
            assert scan_replies(session, get_settings()).replies == ["rh@acmetel.com.tn"]

        _fake_mailbox(monkeypatch, [second])
        with app_db.session_scope() as session:
            assert scan_replies(session, get_settings()).replies == ["rh@acmetel.com.tn"]

    def test_the_same_message_twice_is_announced_once(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The guard that makes all of the above safe: the mailbox is re-read
        every fifteen minutes over the same window, so without `_store`'s
        Message-ID check this would ping four times an hour forever."""
        _contacted(app_db, "rh@acmetel.com.tn")
        same = _message("rh@acmetel.com.tn", "Re: application", "Yes, let us talk.")
        _fake_mailbox(monkeypatch, [same])
        with app_db.session_scope() as session:
            assert scan_replies(session, get_settings()).replies == ["rh@acmetel.com.tn"]
        with app_db.session_scope() as session:
            assert scan_replies(session, get_settings()).replies == []

    def test_an_opt_out_is_announced_once_not_twice(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """It has its own, louder notification. Appearing in both lists would
        send two messages about one event."""
        _contacted(app_db, "rh@acmetel.com.tn")
        _fake_mailbox(monkeypatch, [
            _message("rh@acmetel.com.tn", "Re: application", "Merci de ne plus me contacter."),
        ])
        with app_db.session_scope() as session:
            report = scan_replies(session, get_settings())
            assert report.opt_outs == ["rh@acmetel.com.tn"]
            assert report.replies == []


class TestLastInboxScanMeansWhatItSays:
    def test_it_moves_when_a_scan_runs_not_when_a_reply_arrives(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from app.db.repositories import last_event

        _fake_mailbox(monkeypatch, [])
        with app_db.session_scope() as session:
            assert last_event(session, "inbox.scanned") is None
            scan_replies(session, get_settings())
            assert last_event(session, "inbox.scanned") is not None, (
                "the dashboard would still report the inbox as never scanned"
            )
