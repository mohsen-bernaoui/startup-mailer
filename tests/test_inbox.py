"""Bounce and reply parsing.

Every fixture here is one the previous implementation got wrong. They are kept
verbatim because the failures were not edge cases: the parser could not read the
machine-readable half of *any* bounce, and the opt-out matcher blocked a company
for inviting you to their office.
"""

from __future__ import annotations

import email
from email.message import Message

import pytest

from app.inbox.bounces import failed_recipient
from app.inbox.client import body_text, is_own_mail
from app.inbox.replies import is_auto_reply, is_opt_out, opt_out_phrase
from app.settings import NOTIFICATION_HEADER, Settings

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
