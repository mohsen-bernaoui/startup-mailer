"""The mail this application sends its owner.

Every notification used to be one line of prose, sent as plain text, with the
subject taken from the first line of that body - so for a reply, a bounce or the
daily digest the subject and the body were the same string, and an inbox full of
them could not be triaged without opening every one.

These tests hold the two properties that fix is made of: a subject says
something the body does not, and one description renders to both parts so they
cannot drift.

The last class here guards the property the whole Gmail account depends on and
that this change came closest to breaking.
"""

from __future__ import annotations

import re

import pytest

from app.notify import compose
from app.notify.render import Figures, Lead, Message, Note, Rows, Status, Table

CAMPAIGNS = [
    {"id": 9, "name": "JAGOS", "state": "running", "created_at": None,
     "sent": 154, "replied": 5},
    {"id": 7, "name": "Hail marry.FR", "state": "done", "created_at": None,
     "sent": 5, "replied": 0},
    {"id": 3, "name": "Sketch", "state": "draft", "created_at": None,
     "sent": 0, "replied": 0},
]

OUTCOME = {
    "id": 9, "name": "JAGOS", "state": "running", "sent": 154, "replied": 5,
    "reply_rate": 0.0325, "bounced": 10, "bounce_rate": 0.0649, "pending": 403,
    "skipped": 19, "days": 5, "replies_total": 8, "replies_auto": 3,
    "followups": {"scheduled": 278, "sent": 0, "cancelled": 30, "next_due": None},
    "repliers": [
        {"email": "job@sampleapps.com", "kind": "auto", "subject": "Re: Candidature",
         "campaign": "JAGOS", "received_at": "2026-09-07T13:53:49", "automatic": True},
        {"email": "job@sampleidea.tn", "kind": "unknown", "subject": "Re: Candidature",
         "campaign": "JAGOS", "received_at": "2026-09-08T07:10:43", "automatic": False},
    ],
}

STATE = {"ready": True, "problems": [], "sent_today": 50, "ceiling": 50,
         "window": "09:10-15:00"}

#: The real pause, with the numbers the guard actually read on the night it
#: first fired. Kept concrete so the subject asserted below is the subject that
#: went to a phone.
PAUSE = {
    "campaign_id": 9,
    "name": "JAGOS",
    "reason": "bounce rate 6.3% over the last 7 days (10/159) - above the 5% "
              "the list is held to",
    "bounced": 10,
    "contacted": 159,
    "window_days": 7,
}


def every_message() -> list[Message]:
    return [
        compose.control_thread(state=STATE, campaigns=CAMPAIGNS),
        compose.command_help(),
        compose.stats_overview(CAMPAIGNS),
        compose.stats_overview([]),
        compose.campaign_stats(OUTCOME),
        compose.command_refused("no campaign called “x”", known=["JAGOS"]),
        compose.command_applied("pause", "JAGOS", "paused"),
        compose.campaign_paused(**PAUSE),
    ]


class TestASubjectSaysSomethingTheBodyDoesNot:
    """The defect, stated as a rule.

    `_subject` promoted the first line of the body, and `summary.py`'s docstring
    admitted the contract: "the first line is the headline, because that is what
    becomes the email subject". For a one-line notification the two were
    identical.
    """

    @pytest.mark.parametrize("message", every_message(), ids=lambda m: m.subject[:30])
    def test_the_subject_is_not_the_first_line_of_the_body(self, message: Message) -> None:
        first = message.text.strip().splitlines()[0].strip()
        assert message.subject.strip() != first, (
            "the subject is the body's first line again"
        )

    @pytest.mark.parametrize("message", every_message(), ids=lambda m: m.subject[:30])
    def test_every_message_has_a_written_subject(self, message: Message) -> None:
        assert message.subject.strip()
        assert len(message.subject) <= 90, "longer than a phone shows"

    def test_the_subject_carries_the_number_you_decide_on(self) -> None:
        """A subject worth reading in a list says what happened, not what kind of
        thing happened."""
        assert "154" in compose.campaign_stats(OUTCOME).subject
        assert "5 replies" in compose.campaign_stats(OUTCOME).subject
        assert "1 active" in compose.stats_overview(CAMPAIGNS).subject

    def test_an_hourly_pause_reports_the_hour(self) -> None:
        """The gap this closes. The figures were always the sustained window, so
        a spike on a campaign whose week is fine produced

            paused — 2.0% bounce rate over 7 days

        above a reason saying 25% in the last hour: accurate in every part, and
        reassuring in the two places that are read first."""
        spike = compose.campaign_paused(
            **{**PAUSE,
               "reason": "bounce rate 25% over the last hour (3/12)",
               "check": "hourly", "hourly": (3, 12),
               "bounced": 3, "contacted": 150},
        )
        assert "25.0%" in spike.subject, f"the hour is not in the subject: {spike.subject!r}"
        assert "2.0%" not in spike.subject, "the calm number is still the headline"
        assert "hour" in spike.subject
        # The week is still shown, because it is what the account is judged on.
        assert "2.0%" in spike.text and "150" in spike.text

    def test_a_sustained_pause_still_reports_the_week(self) -> None:
        weekly = compose.campaign_paused(**{**PAUSE, "check": "sustained"})
        assert "6.3%" in weekly.subject
        assert "7 days" in weekly.subject

    def test_it_says_when_the_block_lifts(self) -> None:
        """The first question the alert provokes, and until now it could not
        answer it. A moment rather than a date: the window is a rolling seven
        days, so the block lifts partway through a day."""
        answered = compose.campaign_paused(
            **{**PAUSE, "clears_at": "2026-09-13T09:10:30", "auto_resume": True}
        )
        assert "13 Sep" in answered.text
        assert "09:10" in answered.text
        assert "on its own" in answered.text

        manual = compose.campaign_paused(
            **{**PAUSE, "clears_at": "2026-09-13T09:10:30", "auto_resume": False}
        )
        assert "Campaigns screen" in manual.text
        assert "on its own" not in manual.text

    def test_the_pause_subject_carries_the_rate(self) -> None:
        """The one this rule was written for. It used to arrive as the body's
        first line cut at ninety characters - "...(10/159) - above the 5" - so
        the number that decides whether you stop what you are doing was the part
        that got truncated away."""
        subject = compose.campaign_paused(**PAUSE).subject
        assert "6.3%" in subject, f"the rate is not in the subject: {subject!r}"
        assert "JAGOS" in subject, "which campaign stopped is not in the subject"
        assert not subject.endswith("the 5"), "truncated mid-sentence again"


class TestOneDescriptionTwoOutputs:
    """The plain part is written, not stripped from the HTML: it is what the
    command parser reads and what a watch renders."""

    @pytest.mark.parametrize("message", every_message(), ids=lambda m: m.subject[:30])
    def test_both_parts_exist_and_carry_the_content(self, message: Message) -> None:
        assert message.text.strip(), "no plain part"
        assert message.html.strip().startswith("<!DOCTYPE html>")

    def test_a_table_survives_into_plain_text(self) -> None:
        """A table rendered only in HTML is a table half the clients cannot read."""
        text = compose.stats_overview(CAMPAIGNS).text
        assert "JAGOS" in text and "154" in text
        assert "Campaign" in text, "the header row is missing from the plain part"

    def test_the_plain_part_has_no_markup(self) -> None:
        """Tags, not every angle bracket: `<name>` in the command table is the
        syntax you type, and it belongs in both parts."""
        tag = re.compile(r"</?(?:p|div|table|td|tr|span|h1|style|body)\b", re.I)
        for message in every_message():
            assert not tag.search(message.text), f"tags leaked into {message.subject!r}"

    def test_values_are_escaped_in_the_html(self) -> None:
        message = compose.command_refused('no campaign called "<b>x</b>"')
        assert "<b>x</b>" not in message.html
        assert "&lt;b&gt;" in message.html


class TestItSurvivesDarkMode:
    """Gmail on Android partially inverts: it flips light grounds and leaves some
    text alone. A design that leans on a background colour to carry meaning stops
    carrying it."""

    def test_no_pure_black_or_white(self) -> None:
        for message in every_message():
            markup = message.html.lower()
            for banned in ("#ffffff", "#fff;", "#000000", "#000;"):
                assert banned not in markup, f"{banned} in {message.subject!r}"

    def test_status_is_carried_by_a_rule_and_a_word_not_a_fill(self) -> None:
        html = compose.command_refused("something went wrong").html
        assert "border-left" in html, "status has no rule"
        assert "something went wrong" in html, "status has no words"
        assert "background:#" not in html.replace("background:#f7f8fa", "").replace(
            "background:#fdfdfe", ""
        ), "status leans on a fill"

    def test_every_cell_that_holds_words_states_its_own_colour(self) -> None:
        """Nothing that carries text inherits its colour from whatever the client
        decided. The structural cells that only hold padding are not text and do
        not need one."""
        html = compose.campaign_stats(OUTCOME).html
        content = [c for c in re.findall(r"<t[dh][^>]*>", html) if "font:" in c]
        assert content, "no content cells found - the test is looking at nothing"
        for cell in content:
            assert "color:" in cell, f"a cell with no colour of its own: {cell[:70]}"


class TestTheOverviewAnswersTheQuestion:
    def test_active_finished_and_the_names_of_the_rest(self) -> None:
        """A draft you started and abandoned is exactly what you want named when
        you ask what is going on."""
        text = compose.stats_overview(CAMPAIGNS).text
        assert "JAGOS" in text
        assert "Hail marry.FR" in text
        assert "Sketch" in text, "a draft was dropped from the overview"

    def test_nothing_at_all_is_a_sentence_not_an_empty_table(self) -> None:
        message = compose.stats_overview([])
        assert "No campaigns yet" in message.subject
        assert message.text.strip()

    def test_a_campaign_reply_names_who_answered(self) -> None:
        text = compose.campaign_stats(OUTCOME).text
        assert "job@sampleidea.tn" in text
        assert "automatic" in text, "the human/robot split is not shown"

    def test_a_dangerous_bounce_rate_is_called_out(self) -> None:
        """Google names 5% as a suspension trigger and this campaign is over it."""
        text = compose.campaign_stats(OUTCOME).text
        assert "5%" in text and "risk" in text


class TestTheCampaignMessagesStayPlainText:
    """The property the whole account depends on, and the one this change came
    closest to breaking.

    `build_message` assembles the job applications, and the reason they carry no
    HTML part, no tracking pixel and no shortened links is that those are what
    push a personal application into spam. The HTML lives in a different module
    so that function cannot learn how.
    """

    def test_a_campaign_message_has_exactly_one_plain_part(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.sending.smtp_client import build_message
        from app.settings import get_settings

        message = build_message(
            to="rh@example.tn", subject="Candidature", body="Bonjour,",
            settings=get_settings(),
        )
        assert not message.is_multipart()
        assert message.get_content_type() == "text/plain"

    def test_build_message_cannot_be_given_html(self) -> None:
        """Not "does not by default" - cannot. The keyword does not exist."""
        import inspect

        from app.sending.smtp_client import build_message

        assert "html" not in inspect.signature(build_message).parameters

    def test_the_notification_builder_is_a_different_function(self) -> None:
        from app.notify import message as notify_message
        from app.sending import smtp_client

        assert notify_message.build_notification is not smtp_client.build_message

    def test_a_notification_is_multipart_with_text_first(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from app.notify.message import build_notification
        from app.settings import get_settings

        built = build_notification(
            to="me@gmail.com", subject="s", text="plain", html="<p>rich</p>",
            settings=get_settings(),
        )
        parts = [p.get_content_type() for p in built.walk() if not p.is_multipart()]
        assert parts == ["text/plain", "text/html"], "plain must come first"


class TestBlocksRenderInBothDirections:
    """The block vocabulary is deliberately small. These hold each one to
    producing something in both outputs, so a new block cannot be added that
    renders in HTML and vanishes from the plain part."""

    @pytest.mark.parametrize("block", [
        Lead("a sentence"),
        Note("an aside"),
        Status("warn", "something to decide"),
        Figures([("5", "replies", "ok")]),
        Rows([("State", "running")]),
        Table(headers=["A", "B"], rows=[["1", "2"]], numeric={1}),
    ], ids=lambda b: type(b).__name__)
    def test_a_block_says_the_same_thing_in_both(self, block) -> None:  # type: ignore[no-untyped-def]
        from app.notify.render import to_html, to_text

        message = Message(subject="s", blocks=[block])
        text, html = to_text([block]), to_html(message)
        assert text.strip(), f"{type(block).__name__} renders nothing as text"
        assert "<" in html
