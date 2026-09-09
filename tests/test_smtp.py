"""Message assembly and the dry-run writer.

The attachment is the whole point of the mail, and nothing verified it was
actually attached, correctly named, or readable back out.
"""

from __future__ import annotations

import email
from pathlib import Path

import pytest

from app.sending.smtp_client import build_message, write_preview
from app.settings import Settings

BODY = "Hello,\n\nMy CV is attached.\n"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        sender_name="Mohsen Bernaoui",
        gmail_user="me@gmail.com",
        reply_to="me@gmail.com",
        data_dir=tmp_path,
    )


@pytest.fixture
def resume(tmp_path: Path) -> Path:
    path = tmp_path / "cv.pdf"
    path.write_bytes(b"%PDF-1.4\n" + b"x" * 2048 + b"\n%%EOF\n")
    return path


class TestBuildMessage:
    def test_headers(self, settings: Settings) -> None:
        message = build_message(
            to="rh@acmetel.com.tn", subject="Application", body=BODY, settings=settings
        )
        assert message["To"] == "rh@acmetel.com.tn"
        assert message["Subject"] == "Application"
        assert "Mohsen Bernaoui" in str(message["From"])
        assert "me@gmail.com" in str(message["From"])
        assert message["Reply-To"] == "me@gmail.com"
        assert message["Message-ID"], "a Message-ID is needed for threading and deliverability"
        assert message["Date"]

    def test_plain_text_only(self, settings: Settings) -> None:
        """No HTML part, no tracking pixel: for a personal application those
        only cost deliverability."""
        message = build_message(
            to="rh@x.tn", subject="s", body=BODY, settings=settings
        )
        types = {part.get_content_type() for part in message.walk()}
        assert "text/html" not in types

    def test_threading_headers_do_not_bring_html_with_them(
        self, settings: Settings, resume: Path
    ) -> None:
        """This function's docstring promises the campaign sender stays plain
        text, and threading is the first thing ever added to its signature.
        Addressing is not content: In-Reply-To adds nothing to render and nothing
        to track."""
        message = build_message(
            to="rh@x.tn", subject="Re: s", body=BODY, settings=settings,
            attachment=resume,
            in_reply_to="<initial@mailer.test>",
            references="<initial@mailer.test>",
        )
        types = {part.get_content_type() for part in message.walk()}
        assert "text/html" not in types

    def test_a_follow_up_names_the_thread_it_continues(self, settings: Settings) -> None:
        """The follow-up subjects have always begun "Re:" while the message
        carried no threading headers at all - a new conversation claiming to
        answer one that was not there."""
        message = build_message(
            to="rh@x.tn", subject="Re: Application", body=BODY, settings=settings,
            in_reply_to="<initial@mailer.test>",
            references="<initial@mailer.test> <followup1@mailer.test>",
        )
        assert message["In-Reply-To"] == "<initial@mailer.test>"
        assert message["References"] == "<initial@mailer.test> <followup1@mailer.test>"

    def test_references_falls_back_to_the_parent(self, settings: Settings) -> None:
        """A client that reads only In-Reply-To threads correctly; one that reads
        References threads reliably. Never send the first without the second."""
        message = build_message(
            to="rh@x.tn", subject="Re: s", body=BODY, settings=settings,
            in_reply_to="<initial@mailer.test>",
        )
        assert message["References"] == "<initial@mailer.test>"

    def test_a_first_message_starts_its_own_thread(self, settings: Settings) -> None:
        """An empty In-Reply-To header is worse than no header at all - some
        filters read a malformed one as a forgery attempt."""
        message = build_message(to="rh@x.tn", subject="s", body=BODY, settings=settings)
        assert message["In-Reply-To"] is None
        assert message["References"] is None

    def test_attaches_the_cv(self, settings: Settings, resume: Path) -> None:
        message = build_message(
            to="rh@x.tn", subject="s", body=BODY, settings=settings, attachment=resume
        )
        attachments = [
            part for part in message.walk() if part.get_filename() is not None
        ]
        assert len(attachments) == 1
        assert attachments[0].get_filename() == "cv.pdf"
        assert attachments[0].get_content_type() == "application/pdf"
        assert attachments[0].get_payload(decode=True) == resume.read_bytes()

    def test_body_survives_intact(self, settings: Settings, resume: Path) -> None:
        message = build_message(
            to="rh@x.tn", subject="s", body=BODY, settings=settings, attachment=resume
        )
        text = next(
            part.get_payload(decode=True).decode()
            for part in message.walk()
            if part.get_content_type() == "text/plain"
        )
        assert "My CV is attached." in text

    def test_no_attachment_is_allowed(self, settings: Settings) -> None:
        message = build_message(to="rh@x.tn", subject="s", body=BODY, settings=settings)
        assert not [p for p in message.walk() if p.get_filename()]

    def test_a_missing_attachment_does_not_raise(
        self, settings: Settings, tmp_path: Path
    ) -> None:
        message = build_message(
            to="rh@x.tn",
            subject="s",
            body=BODY,
            settings=settings,
            attachment=tmp_path / "absent.pdf",
        )
        assert not [p for p in message.walk() if p.get_filename()]

    def test_unicode_in_the_subject_and_body(self, settings: Settings) -> None:
        message = build_message(
            to="rh@x.tn",
            subject="Candidature - Société Générale",
            body="Bonjour,\n\nJ'ai attaché mon CV.\n",
            settings=settings,
        )
        parsed = email.message_from_bytes(bytes(message))
        assert "Société" in str(email.header.make_header(email.header.decode_header(
            parsed["Subject"]
        )))


class TestWritePreview:
    def test_writes_a_readable_eml(self, settings: Settings, resume: Path) -> None:
        """A dry run is only worth something if the file proves the CV is
        attached and opens."""
        message = build_message(
            to="rh@x.tn", subject="s", body=BODY, settings=settings, attachment=resume
        )
        path = write_preview(message, settings.preview_dir / "campaign-1", 1)
        assert path.name == "0001.eml"

        reread = email.message_from_bytes(path.read_bytes())
        assert reread["To"] == "rh@x.tn"
        attachment = next(p for p in reread.walk() if p.get_filename())
        assert attachment.get_payload(decode=True) == resume.read_bytes()

    def test_numbering_is_zero_padded_and_ordered(
        self, settings: Settings
    ) -> None:
        message = build_message(to="a@x.tn", subject="s", body=BODY, settings=settings)
        directory = settings.preview_dir / "campaign-2"
        names = [write_preview(message, directory, n).name for n in (1, 2, 10)]
        assert names == ["0001.eml", "0002.eml", "0010.eml"]
        assert names == sorted(names), "files must sort into send order"
