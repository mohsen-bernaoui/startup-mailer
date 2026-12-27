"""Bounce and reply parsing.

Every fixture here is one the previous implementation got wrong. They are kept
verbatim because the failures were not edge cases: the parser could not read the
machine-readable half of *any* bounce, and the opt-out matcher blocked a company
for inviting you to their office.
"""

from __future__ import annotations

import contextlib
import email
from datetime import datetime, timedelta
from email.message import Message

import pytest
from sqlalchemy import select

from app.db.models import Event, Recipient, RecipientStatus, Reply, Send, SendStatus
from app.inbox.bounces import failed_recipient
from app.inbox.client import LOOKBACK_DAYS, ImapError, body_text, is_own_mail
from app.inbox.replies import (
    MAX_LOOKBACK_DAYS,
    is_auto_reply,
    is_opt_out,
    opt_out_phrase,
    scan_replies,
)
from app.settings import NOTIFICATION_HEADER, Settings, get_settings

OWN = "owner@gmail.com"
DEAD = "rh@deadcompany.tn"
#: A company we wrote to, who writes back.
REPLIER = "rh@replied.tn"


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


def html_message(markup: str, charset: str = "utf-8") -> Message:
    return email.message_from_bytes(
        f"Content-Type: text/html; charset={charset}\n\n{markup}".encode(charset)
    )


class TestAnHtmlBodyIsReadable:
    """Most corporate mail is HTML, and the matchers were being handed markup.

    `Votre <b>candidature</b> n'a pas été retenue.` classified as `unknown`; the
    same sentence in plain text classified as `refusal`. One tag between two
    words was enough. The stored body was 2,850 characters of `<div style=…>`
    around about four hundred characters of French.
    """

    def test_the_tags_come_out(self) -> None:
        text = body_text(html_message("<div>Bonjour,</div><div>Merci beaucoup.</div>"))
        assert "<div" not in text
        assert "Bonjour," in text and "Merci beaucoup." in text

    def test_a_phrase_split_by_a_tag_is_whole_again(self) -> None:
        """The specific defect: markup inside a sentence defeated every
        pattern."""
        from app.db.models import ReplyKind
        from app.inbox.replies import classify_reply

        text = body_text(html_message("<p>Votre <b>candidature</b> n'a pas été retenue.</p>"))
        assert classify_reply("Re: Candidature", {}, text)[0] == ReplyKind.REFUSAL.value

    def test_an_opt_out_survives_html(self) -> None:
        """This is the part that is a promise, not a nicety. The templates say
        replying to stop works, and it quietly depended on the sender not using
        HTML."""
        from app.inbox.replies import opt_out_phrase

        entity = body_text(html_message("<p>Merci de nous d&eacute;sabonner.</p>"))
        tagged = body_text(html_message("<p>Merci de nous <b>désabonner</b>.</p>"))
        assert opt_out_phrase(entity)
        assert opt_out_phrase(tagged)

    def test_entities_become_the_characters_they_stand_for(self) -> None:
        """`l&#39;ensemble` is what Outlook and every web form send, and an
        apostrophe the patterns cannot see is an apostrophe that stops them
        matching."""
        assert "l'ensemble" in body_text(html_message("<p>l&#39;ensemble</p>"))

    def test_a_stylesheet_is_not_the_message(self) -> None:
        markup = "<head><style>.x{color:red;font-family:Arial}</style></head><p>Bonjour.</p>"
        text = body_text(html_message(markup))
        assert "Bonjour." in text
        assert "color" not in text and "Arial" not in text

    def test_lines_survive_so_the_quoted_history_can_be_cut(self) -> None:
        """`_strip_quoted` works line by line. Collapsing the body to one line
        would put our own quoted template back into every reply."""
        text = body_text(html_message("<div>Bonjour</div><div>Merci</div>"))
        assert text.splitlines()[0].strip() == "Bonjour"

    def test_plain_text_wins_when_the_message_carries_both(self) -> None:
        """Both parts used to be concatenated, so the body was stored twice -
        once as prose and once as the markup saying the same thing."""
        message = email.message_from_bytes(
            b"""Content-Type: multipart/alternative; boundary="X"

--X
Content-Type: text/plain; charset=utf-8

Bonjour, merci.
--X
Content-Type: text/html; charset=utf-8

<div>Bonjour, merci.</div>
--X--
"""
        )
        assert body_text(message).strip() == "Bonjour, merci."

    def test_a_declared_charset_is_honoured(self) -> None:
        """A French body sent as Windows-1252 decodes to mojibake under UTF-8,
        and mojibake matches none of the accented patterns."""
        text = body_text(html_message("<p>Votre candidature a été reçue.</p>", "cp1252"))
        assert "été reçue" in text

    def test_markup_that_will_not_parse_is_kept_not_dropped(self) -> None:
        """A message that will not parse may still be a reply."""
        from app.inbox.client import html_to_text

        assert "retenue" in html_to_text("<p>candidature non retenue<<<>")

    def test_the_delivery_status_headers_survive_an_html_bounce(self) -> None:
        """Bounces read this too, and the machine-readable verdict must not be
        lost because the human half happened to be HTML."""
        text = body_text(dsn("Address not found"))
        assert "Status: 5.1.1" in text and "Address not found" in text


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
        assert result.address == DEAD, name
        assert result.permanent is True, name

    def test_soft_bounces_stay_in_rotation(self) -> None:
        result = failed_recipient(dsn("Mailbox full", status="4.2.2"), OWN)
        assert result is not None
        assert (result.address, result.permanent) == (DEAD, False)

    def test_it_keeps_the_code_it_used_to_throw_away(self) -> None:
        """Only the leading digit was ever read, to decide `permanent`, and the
        rest was discarded - so the one language-independent statement of *why*
        an address failed went straight in the bin, and every bounced row in the
        database ended up carrying the same placeholder string."""
        result = failed_recipient(dsn("Address not found", status="5.1.1"), OWN)
        assert result is not None
        assert result.code == "5.1.1"
        assert result.reason == "no_mailbox"
        assert "5.1.1" in result.detail

    @pytest.mark.parametrize(("status", "expected"), [
        ("5.1.1", "no_mailbox"),    # the address was guessed wrong
        ("5.1.2", "no_domain"),     # the domain is dead
        ("5.4.4", "no_domain"),
        ("5.2.2", "mailbox_full"),  # temporary; the address is fine
        ("5.7.1", "blocked"),       # reputation - a different problem entirely
        ("5.7.26", "blocked"),
        ("5.3.0", "unknown"),       # kept as itself, not forced into a bucket
    ])
    def test_the_code_decides_the_reason(self, status: str, expected: str) -> None:
        """The whole point of recording this. A bounce rate made of `no_mailbox`
        says clean the list; the same rate made of `blocked` says stop sending.
        Both read as "6.3%" before."""
        result = failed_recipient(dsn("something went wrong", status=status), OWN)
        assert result is not None
        assert result.reason == expected

    def test_the_wording_beats_a_policy_code(self) -> None:
        """The correction the live data forced, and the most expensive way this
        could be wrong.

        `5.7.x` means "refused by policy" and says nothing about *whose* policy;
        real servers use it for everything from a spam verdict to a missing
        mailbox they would rather not confirm. Trusting the class over the
        wording read `550 5.7.0 Requested action not taken: mailbox unavailable`
        as a reputation problem - on a domain with a live MX record. `blocked` is
        the bucket that says stop sending, so a false one halts a campaign over
        an address that was simply guessed wrong.
        """
        from app.inbox.bounces import bounce_reason

        assert bounce_reason("5.7.0", "550 Requested action not taken: mailbox "
                                      "unavailable") == "no_mailbox"
        assert bounce_reason("5.7.1", "550 rejected: message looks like spam") == "blocked"
        # A refusal that explains itself no other way still lands in `blocked`,
        # because a policy code with nothing to read is what that bucket is for.
        assert bounce_reason("5.7.1", "554 refused") == "blocked"

    def test_a_recipient_side_refusal_is_not_a_reputation_problem(self) -> None:
        """`Relay access denied` is a server declining to route for an address.
        Their configuration, not our reputation, and the MX resolves fine - so
        neither `blocked` nor `no_domain` gives advice that applies, and the
        honest answer is that this one cannot be read.

        Asserted **with the code**, which is the whole point. The first version
        of this test passed an empty code and only proved the wording did not
        match, while the real DSN carries `5.7.1` and reached `blocked` through
        the policy-class fallback anyway. A test that cannot see the live
        behaviour is worse than no test, because it reports confidence.
        """
        from app.inbox.bounces import bounce_reason

        real = "554 5.7.1 <contact@sample-time.com>: Relay access denied"
        assert bounce_reason("5.7.1", real) == "unknown"
        assert bounce_reason("5.7.1", real) != "blocked"

    def test_prose_classifies_when_there_is_no_code(self) -> None:
        """The fallback, and only the fallback: it works on English Gmail wording
        and nothing else, which is why the code is tried first."""
        from app.inbox.bounces import bounce_reason

        assert bounce_reason("", "550 domain not found") == "no_domain"
        assert bounce_reason("", "Address not found") == "no_mailbox"
        assert bounce_reason("", "message blocked due to policy") == "blocked"

    def test_an_unreadable_bounce_is_unknown_not_invented(self) -> None:
        assert failed_recipient(dsn("something odd", status="5.9.9"), OWN).reason == "unknown"  # type: ignore[union-attr]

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
        assert result.address == DEAD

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
        """Mail from a company nobody applied to is ordinary correspondence. It
        is counted so an unexpected one can be noticed, and not stored: a scan of
        the inbox is not a licence to copy the owner's private mail."""
        _contacted(app_db, "rh@acmetel.com.tn")
        _fake_mailbox(monkeypatch, [
            _message("someone.else@othercompany.tn", "Re: application", "Thanks, interested."),
        ])
        with app_db.session_scope() as session:
            report = scan_replies(session, get_settings())
            assert report.unmatched == ["someone.else@othercompany.tn"]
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


class TestABlipDoesNotFailAScan:
    """The container's DNS went away for fifty-three seconds and took three
    scans down with it - reply, command and bounce - plus the alert about it,
    since that goes out over SMTP and needed the same DNS.

    The connect had no retry: one `gaierror` and the whole scan was over.
    """

    @pytest.fixture(autouse=True)
    def _credentials(self, monkeypatch):  # type: ignore[no-untyped-def]
        """The connect refuses to start without them, and CI has no .env."""
        monkeypatch.setenv("GMAIL_USER", "tester@gmail.com")
        monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcdefghijklmnop")
        get_settings.cache_clear()
        yield
        get_settings.cache_clear()

    def _settings(self):  # type: ignore[no-untyped-def]
        return get_settings()

    def test_it_retries_and_succeeds(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from app.inbox import client

        attempts: list[int] = []
        selected: list[bool] = []

        class FakeConnection:
            def login(self, *_a):  # type: ignore[no-untyped-def]
                return None

            def select(self, _folder, readonly=False):  # type: ignore[no-untyped-def]
                selected.append(readonly)

            def logout(self):  # type: ignore[no-untyped-def]
                return None

        def flaky(*_args, **_kwargs):  # type: ignore[no-untyped-def]
            attempts.append(1)
            if len(attempts) < 3:
                raise OSError(-2, "Name or service not known")
            return FakeConnection()

        monkeypatch.setattr(client.imaplib, "IMAP4_SSL", flaky)
        monkeypatch.setattr(client.time, "sleep", lambda _s: None)

        with client.mailbox(self._settings()) as connection:
            assert isinstance(connection, FakeConnection)
        assert len(attempts) == 3, "it gave up before the network came back"
        assert selected == [True], "a scan must not mark the owner's mail as read"

    def test_a_real_outage_still_fails_with_the_reason(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from app.inbox import client

        attempts: list[int] = []

        def dead(*_args, **_kwargs):  # type: ignore[no-untyped-def]
            attempts.append(1)
            raise OSError(-2, "Name or service not known")

        monkeypatch.setattr(client.imaplib, "IMAP4_SSL", dead)
        monkeypatch.setattr(client.time, "sleep", lambda _s: None)

        with pytest.raises(ImapError) as caught, client.mailbox(self._settings()):
            pass
        assert len(attempts) == client.CONNECT_ATTEMPTS
        assert "Name or service not known" in str(caught.value), (
            "the reason was lost, and it is the only thing that says what to fix"
        )

    def test_the_retry_is_on_the_connect_not_the_scan(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A session that connects and then fails mid-read must not be re-walked.
        The command scanner acts on what it reads, so replaying a partial pass
        could pause a campaign twice."""
        from app.inbox import client

        connects: list[int] = []

        class FailsAfterLogin:
            def login(self, *_a):  # type: ignore[no-untyped-def]
                raise TimeoutError("the read operation timed out")

            def logout(self):  # type: ignore[no-untyped-def]
                return None

        def once(*_args, **_kwargs):  # type: ignore[no-untyped-def]
            connects.append(1)
            return FailsAfterLogin()

        monkeypatch.setattr(client.imaplib, "IMAP4_SSL", once)
        monkeypatch.setattr(client.time, "sleep", lambda _s: None)

        with pytest.raises(TimeoutError), client.mailbox(self._settings()):
            pass
        assert len(connects) == 1, "a failure after connecting was retried"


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


class TestAReplyFromAnyoneAtTheCompany:
    """We write to `job@` and a person answers from their own address.

    The join was on the exact address, so that answer was a stranger: no row, no
    notification, an entry in `unmatched` and nothing else - even though
    `Reply.recipient_id` is nullable precisely because the model already said
    these must be kept.
    """

    def test_a_colleague_at_the_same_company_is_a_reply(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        recipient = _contacted(app_db, "job@sampleapps.com")
        _fake_mailbox(monkeypatch, [
            _message("sarah@sampleapps.com", "Re: Candidature", "Etes-vous disponible jeudi ?"),
        ])
        with app_db.session_scope() as session:
            report = scan_replies(session, get_settings())
            assert report.replies == ["sarah@sampleapps.com"], "the address you would answer"
            assert report.from_colleagues == ["sarah@sampleapps.com"]
            assert report.unmatched == []
            # The company answered, so the address we wrote to stops being chased.
            assert session.get(Recipient, recipient).status == RecipientStatus.REPLIED.value

    def test_it_is_stored_against_the_address_we_wrote_to(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Kept, and traceable to the application it answers."""
        recipient = _contacted(app_db, "job@sampleapps.com")
        _fake_mailbox(monkeypatch, [
            _message("sarah@sampleapps.com", "Re: Candidature", "Merci, nous revenons vers vous."),
        ])
        with app_db.session_scope() as session:
            scan_replies(session, get_settings())
            reply = session.execute(select(Reply)).scalars().one()
            assert reply.from_email == "sarah@sampleapps.com"
            assert reply.recipient_id == recipient

    def test_a_consumer_domain_does_not_open_the_floodgates(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The extracted list contains consumer addresses. Matching on domain
        without this would make every personal message in the mailbox a reply
        from `gmail.com`."""
        _contacted(app_db, "someone@gmail.com")
        _fake_mailbox(monkeypatch, [
            _message("mum@gmail.com", "dinner", "Are you coming on Sunday?"),
        ])
        with app_db.session_scope() as session:
            report = scan_replies(session, get_settings())
            assert report.replies == []
            assert report.unmatched == ["mum@gmail.com"]
            assert session.execute(select(Reply)).scalars().all() == []


class TestTheSearchWindowCoversTheGap:
    """`search_since` looked back exactly seven days from now, which is right
    while the scanner runs and wrong the moment it stops. IMAP has been
    unreachable here once already; eight days of it and day one is never searched
    by anything, ever."""

    def _days_asked_for(self, monkeypatch, messages: list[Message]) -> list[int]:  # type: ignore[no-untyped-def]
        asked: list[int] = []

        @contextlib.contextmanager
        def fake_mailbox(_settings, folder="INBOX"):  # type: ignore[no-untyped-def]
            yield object()

        def fake_search(_c, _criteria, days=7):  # type: ignore[no-untyped-def]
            asked.append(days)
            return [str(i).encode() for i in range(len(messages))]

        monkeypatch.setattr("app.inbox.replies.mailbox", fake_mailbox)
        monkeypatch.setattr("app.inbox.replies.search_since", fake_search)
        monkeypatch.setattr(
            "app.inbox.replies.fetch", lambda _c, uid: messages[int(uid.decode())]
        )
        return asked

    def test_the_usual_case_is_the_usual_window(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        asked = self._days_asked_for(monkeypatch, [])
        with app_db.session_scope() as session:
            scan_replies(session, get_settings())        # records the first scan
            scan_replies(session, get_settings())
        assert asked == [LOOKBACK_DAYS, LOOKBACK_DAYS]

    def test_a_fortnight_of_silence_is_swept_up(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        asked = self._days_asked_for(monkeypatch, [])
        with app_db.session_scope() as session:
            session.add(Event(
                kind="inbox.scanned", level="info", message="ran",
                ts=datetime.now(get_settings().timezone).replace(tzinfo=None)
                - timedelta(days=14),
            ))
            session.flush()
            scan_replies(session, get_settings())
        assert asked == [15], "the eight days the outage hid would never be searched"

    def test_a_failed_scan_does_not_count_as_covering_anything(  # type: ignore[no-untyped-def]
        self, app_db, monkeypatch
    ) -> None:
        """A scanner failing every fifteen minutes writes `inbox.scanned` every
        fifteen minutes. Reading those as progress would hold the window at seven
        days for exactly as long as the outage lasts."""
        asked = self._days_asked_for(monkeypatch, [])
        now = datetime.now(get_settings().timezone).replace(tzinfo=None)
        with app_db.session_scope() as session:
            session.add(Event(kind="inbox.scanned", level="info", message="ok",
                              ts=now - timedelta(days=20)))
            session.add(Event(kind="inbox.scanned", level="high", message="failed",
                              ts=now - timedelta(minutes=15)))
            session.flush()
            scan_replies(session, get_settings())
        assert asked == [21]

    def test_it_is_capped(self, app_db, monkeypatch) -> None:
        """A database whose events were pruned should not ask Gmail for every
        message since the account was opened."""
        asked = self._days_asked_for(monkeypatch, [])
        with app_db.session_scope() as session:
            session.add(Event(
                kind="inbox.scanned", level="info", message="ran",
                ts=datetime.now(get_settings().timezone).replace(tzinfo=None)
                - timedelta(days=900),
            ))
            session.flush()
            scan_replies(session, get_settings())
        assert asked == [MAX_LOOKBACK_DAYS]

    def test_never_scanned_uses_the_default(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A fresh install has no sends, so it has no replies to find - reaching
        back three months to prove that is waste, not safety."""
        asked = self._days_asked_for(monkeypatch, [])
        with app_db.session_scope() as session:
            scan_replies(session, get_settings())
        assert asked == [LOOKBACK_DAYS]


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


class TestFillingInTheReasonsAfterTheFact:
    """The reason column arrived after the bounces did.

    Ten bounced rows already carried the placeholder "bounce detected via IMAP",
    and the DSNs that explain them are still in the mailbox - so the chart can
    start out useful rather than empty for however long the next bounce takes.

    A one-off, and the constraint that shapes it: `scan_bounces` skips addresses
    already marked bounced deliberately. IMAP search has day granularity, so
    every pass re-reads a week of history, and counting those again re-announced
    the same bounces and crossed the spike threshold for ever. A permanent bypass
    would reopen settled state on every future run to fix something that needs
    fixing once.
    """

    def _already_bounced(self, app_db, email: str, reason: str = "") -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            local, domain = email.split("@")
            recipient = Recipient(
                email=email, domain=domain, local_part=local,
                quality="clean", status=RecipientStatus.BOUNCED.value,
            )
            session.add(recipient)
            session.flush()
            session.add(Send(
                recipient_id=recipient.id, step=0, status=SendStatus.BOUNCED.value,
                smtp_response="bounce detected via IMAP", bounce_reason=reason,
            ))

    def _fake_bounce_mailbox(self, monkeypatch, messages) -> None:  # type: ignore[no-untyped-def]
        """`_fake_mailbox` patches the replies module; both of these read the
        mailbox through their own imports, and patching the wrong one lets a test
        try a real IMAP connection."""

        @contextlib.contextmanager
        def fake_mailbox(_settings, folder="INBOX"):  # type: ignore[no-untyped-def]
            yield object()

        monkeypatch.setattr("app.inbox.bounces.mailbox", fake_mailbox)
        monkeypatch.setattr(
            "app.inbox.bounces.search_since",
            lambda _c, _criteria, **_kw: [str(i).encode() for i in range(len(messages))],
        )
        monkeypatch.setattr(
            "app.inbox.bounces.fetch", lambda _c, uid: messages[int(uid.decode())]
        )

    def _run(self, app_db, monkeypatch, messages):  # type: ignore[no-untyped-def]
        from app.inbox.bounces import backfill_reasons

        self._fake_bounce_mailbox(monkeypatch, messages)
        with app_db.session_scope() as session:
            return backfill_reasons(session, get_settings())

    def test_it_fills_in_a_reason_that_was_never_recorded(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        self._already_bounced(app_db, DEAD)
        filled = self._run(app_db, monkeypatch, [dsn("Address not found", "5.1.1")])

        assert filled == {"no_mailbox": 1}
        with app_db.session_scope() as session:
            send = session.execute(select(Send)).scalars().one()
        assert send.bounce_reason == "no_mailbox"
        assert send.smtp_response != "bounce detected via IMAP", "the real DSN text is the point"

    def test_it_separates_a_dead_domain_from_a_missing_mailbox(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The split this exercise exists to recover: the manual classification
        behind the catch-all decision was three dead domains and seven live
        domains with no such mailbox, and this reproduces it from the codes."""
        self._already_bounced(app_db, DEAD)
        self._already_bounced(app_db, "rh@gone.tn")
        filled = self._run(app_db, monkeypatch, [
            dsn("Address not found", "5.1.1"),
            dsn("Domain not found", "5.1.2", final_recipient="rh@gone.tn"),
        ])

        assert filled == {"no_mailbox": 1, "no_domain": 1}

    def test_running_it_twice_writes_nothing_the_second_time(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """It looks for rows still empty, so it is idempotent by construction
        rather than by a flag somebody has to remember to check."""
        self._already_bounced(app_db, DEAD)
        messages = [dsn("Address not found", "5.1.1")]

        assert self._run(app_db, monkeypatch, messages) == {"no_mailbox": 1}
        assert self._run(app_db, monkeypatch, messages) == {}

    def test_it_leaves_a_reason_that_is_already_there(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        self._already_bounced(app_db, DEAD, reason="blocked")
        assert self._run(app_db, monkeypatch, [dsn("Address not found", "5.1.1")]) == {}

        with app_db.session_scope() as session:
            assert session.execute(select(Send)).scalars().one().bounce_reason == "blocked"

    def test_it_changes_nothing_but_the_reason(self, app_db, monkeypatch) -> None:
        """No recipient status, no cancelled follow-up, no new row, no alert. The
        standing scanner does all of that and this must not - it is filling in a
        column, not re-processing a bounce."""
        self._already_bounced(app_db, DEAD)
        with app_db.session_scope() as session:
            before = session.execute(select(Send)).scalars().one().id

        self._run(app_db, monkeypatch, [dsn("Address not found", "5.1.1")])

        with app_db.session_scope() as session:
            sends = session.execute(select(Send)).scalars().all()
            recipient = session.execute(select(Recipient)).scalars().one()
            events = session.execute(select(Event)).scalars().all()
        assert len(sends) == 1 and sends[0].id == before, "it added a row"
        assert recipient.status == RecipientStatus.BOUNCED.value
        assert events == [], "the backfill announced something"

    def test_the_standing_scan_still_skips_settled_addresses(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The reason the backfill has to be a separate command. If this ever
        stops being true, every hourly pass starts re-processing bounces that
        were closed weeks ago."""
        self._already_bounced(app_db, DEAD)
        self._fake_bounce_mailbox(monkeypatch, [dsn("Address not found", "5.1.1")])

        with app_db.session_scope() as session:
            from app.inbox.bounces import scan_bounces

            report = scan_bounces(session, get_settings())

        assert report.already_known == 1
        assert report.permanent == [], "a settled bounce was processed again"


class TestAReplyNamesTheMessageItAnswers:
    """`Reply.in_reply_to` was read from every reply and compared against nothing,
    because sends did not record the id they went out with.

    So a reply was attributed to the recipient's *most recent* send - which is
    the wrong one in exactly the case that matters: someone answers the initial
    message a fortnight later, after a follow-up has already gone out, and the
    follow-up takes the credit. Every per-template and per-step figure inherited
    it.
    """

    def _thread(self, app_db, address: str) -> tuple[int, int]:  # type: ignore[no-untyped-def]
        """Two sends to one person, initial then follow-up, each with an id."""
        with app_db.session_scope() as session:
            local, domain = address.split("@")
            recipient = Recipient(
                email=address, domain=domain, local_part=local,
                quality="clean", status=RecipientStatus.SENT.value,
            )
            session.add(recipient)
            session.flush()
            initial = Send(
                recipient_id=recipient.id, step=0, status=SendStatus.SENT.value,
                message_id="<initial@mailer.test>",
                sent_at=datetime.now() - timedelta(days=14),
            )
            followup = Send(
                recipient_id=recipient.id, step=1, status=SendStatus.SENT.value,
                message_id="<followup@mailer.test>",
                sent_at=datetime.now() - timedelta(days=1),
            )
            session.add_all([initial, followup])
            session.flush()
            return initial.id, followup.id

    def _reply(self, monkeypatch, headers: dict[str, str]) -> None:  # type: ignore[no-untyped-def]
        lines = [f"From: {REPLIER}", f"To: {OWN}", "Subject: Re: Application"]
        lines += [f"{name}: {value}" for name, value in headers.items()]
        lines += ["", "Thanks, we will be in touch."]
        _fake_mailbox(monkeypatch, [email.message_from_string("\n".join(lines))])

    def _stored(self, app_db):  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            return session.execute(select(Reply)).scalars().one()

    def test_in_reply_to_beats_recency(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The defect, stated directly. They answered the initial message; a
        follow-up went out in between; the follow-up used to take the credit."""
        initial, _followup = self._thread(app_db, REPLIER)
        self._reply(monkeypatch, {"In-Reply-To": "<initial@mailer.test>"})

        with app_db.session_scope() as session:
            scan_replies(session, get_settings())

        reply = self._stored(app_db)
        assert reply.send_id == initial, "the follow-up took credit for the initial"
        assert reply.matched_by == "in_reply_to"

    def test_references_is_read_when_in_reply_to_is_absent(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A few clients thread on References alone, and a forwarded-then-answered
        message carries the original there while In-Reply-To names the forward."""
        initial, _followup = self._thread(app_db, REPLIER)
        self._reply(
            monkeypatch,
            {"References": "<somebody-else@elsewhere> <initial@mailer.test>"},
        )

        with app_db.session_scope() as session:
            scan_replies(session, get_settings())

        reply = self._stored(app_db)
        assert reply.send_id == initial
        assert reply.matched_by == "references"

    def test_recency_remains_the_fallback_and_says_so(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A reply naming nothing we sent is still worth attributing - losing it
        would be worse than guessing. It is labelled a guess, which is the whole
        point of recording how the match was made."""
        _initial, followup = self._thread(app_db, REPLIER)
        self._reply(monkeypatch, {})

        with app_db.session_scope() as session:
            scan_replies(session, get_settings())

        reply = self._stored(app_db)
        assert reply.send_id == followup, "the most recent send is the best guess left"
        assert reply.matched_by == "recent"

    def test_an_id_we_never_sent_does_not_match(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A thread they started themselves, or a quoted id from another
        conversation, must not be read as an answer to one of ours."""
        _initial, _followup = self._thread(app_db, REPLIER)
        self._reply(monkeypatch, {"In-Reply-To": "<not-ours@somewhere.else>"})

        with app_db.session_scope() as session:
            scan_replies(session, get_settings())

        assert self._stored(app_db).matched_by == "recent"

    def test_a_reply_never_matches_another_persons_send(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The id lookup is scoped to the recipient. Message-IDs are unique in
        practice, but an attribution that could cross recipients on a collision
        is one that silently credits the wrong company."""
        initial, _followup = self._thread(app_db, REPLIER)
        other = _contacted(app_db, "someone@elsewhere.tn")
        self._reply(monkeypatch, {"In-Reply-To": "<initial@mailer.test>"})

        with app_db.session_scope() as session:
            scan_replies(session, get_settings())

        reply = self._stored(app_db)
        assert reply.send_id == initial
        assert reply.recipient_id != other


class TestARepliedCannotPredateItsSend:
    """The property that found a bug five days of reading the screen did not.

    `Send.sent_at` stores local wall-clock through `models._now`.
    `Reply.received_at` stored UTC. Both columns are `DateTime` with no timezone,
    so nothing recorded which base a value was in and every send-to-reply
    duration was wrong by the offset - a full hour on Africa/Tunis.

    Invisible while you only read the two numbers separately, and obvious the
    moment you subtract them: an automatic reply arriving within seconds
    measured as minus one hour.
    """

    def test_a_reply_arriving_now_is_not_in_the_past(self, app_db, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The exact failure, reproduced. Gmail stamps `Date` with an offset; if
        that is normalised to UTC while the send is local, the subtraction is
        negative for anything that answers quickly - and auto-replies all do."""
        from datetime import timedelta
        from email.utils import format_datetime

        settings = get_settings()
        sent_at = datetime.now(settings.timezone).replace(tzinfo=None)
        # Their clock, as a real header: the same instant, carrying its offset.
        header = format_datetime(datetime.now(settings.timezone) + timedelta(seconds=30))

        recipient_id = _contacted(app_db, REPLIER)
        with app_db.session_scope() as session:
            session.query(Send).filter(Send.recipient_id == recipient_id).one().sent_at = sent_at

        lines = [f"From: {REPLIER}", f"To: {OWN}", "Subject: Re: Application",
                 f"Date: {header}", "", "Out of office."]
        _fake_mailbox(monkeypatch, [email.message_from_string("\n".join(lines))])
        with app_db.session_scope() as session:
            scan_replies(session, settings)

        with app_db.session_scope() as session:
            reply = session.execute(select(Reply)).scalars().one()
            send = session.query(Send).filter(Send.recipient_id == recipient_id).one()
            latency = (reply.received_at - send.sent_at).total_seconds()

        assert latency >= 0, (
            f"the reply lands {latency / 3600:.1f}h before the message it answers - "
            "the two timestamps are on different clocks again"
        )
        assert latency < 3600, f"{latency}s is too far off for a reply sent 30s later"

    def test_a_header_without_an_offset_is_taken_as_local(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """Some web forms omit the offset. `astimezone` on a naive value assumes
        the *process* timezone, which in a container is UTC and is not what the
        rest of this schema means by a timestamp."""
        from app.inbox.replies import _received_at

        message = email.message_from_string(
            "Date: Mon, 14 Sep 2026 10:30:00\n\nbody\n"
        )
        assert _received_at(message, get_settings()).hour == 10

    def test_an_unreadable_date_falls_back_to_local_now(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.inbox.replies import _received_at

        settings = get_settings()
        message = email.message_from_string("Date: not a date\n\nbody\n")
        drift = abs(
            (_received_at(message, settings)
             - datetime.now(settings.timezone).replace(tzinfo=None)).total_seconds()
        )
        assert drift < 60, "the fallback is on a different clock from the rest"
