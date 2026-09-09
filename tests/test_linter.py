"""Scoring the message, which is the one thing this product never measured.

Sending is instrumented exhaustively here - rate, bounces, kinds, windows,
forecasts. The messages themselves had no measurement at all, and they are the
one input entirely under the owner's control. A campaign can be paced perfectly
and still be ignored.

The checks are counter-intuitive on purpose, because the research is: shorter
wins, plainer wins, boring subject lines win. The tests below use the templates
this product actually ships, so the score is anchored to real copy rather than to
fixtures written to pass.
"""

from __future__ import annotations

import pytest

from app.sending.linter import BODY_WORDS_MAX, reading_grade, score

#: The initial message this product has been sending. Rendered, with the company
#: branch taken, exactly as a recipient receives it.
SHIPPED = """Hello,

My name is Mohsen Bernaoui and I am looking for a Software Engineer position.
I came across Acmetel and wanted to get in touch directly in case you have
an opening, now or in the near future.

I have attached my CV. If there is a better address for applications at
Acmetel, I would be grateful if you could point me to it.

Thank you for your time.

Best regards,
Mohsen Bernaoui
me@gmail.com"""

TIGHT = """Hello,

You may not be hiring, and this takes ten seconds either way.

I am a Software Engineer looking for a role in Tunis. My CV is attached. If
someone else handles hiring at Acmetel, forwarding this on would be a real help.

Thanks,
Mohsen"""


def _checks(subject: str, body: str, **kwargs) -> dict[str, bool]:  # type: ignore[no-untyped-def]
    return {n["check"]: n["ok"] for n in score(subject, body, **kwargs)["notes"]}


class TestItGradesTheMessageThisProductSends:
    """Anchored to the real templates. A linter validated only against fixtures
    written to pass it is a linter that has never been tested."""

    def test_the_shipped_initial_message_is_too_long(self) -> None:
        """Around 110 words against an optimum of 25-75, where the research puts
        83% more replies under 75."""
        result = score("Application for Software Engineer - Mohsen Bernaoui", SHIPPED)
        assert result["words"] > BODY_WORDS_MAX
        assert _checks("s", SHIPPED)["length"] is False

    def test_it_catches_the_opening(self) -> None:
        """"My name is X and I am looking for" - the most-cited mistake in cold
        outreach, and the first line of the message this has been sending."""
        assert _checks("s", SHIPPED)["opening"] is False
        assert _checks("s", TIGHT)["opening"] is True

    def test_it_catches_the_subject(self) -> None:
        """Six words carrying the sender's own name, against a two-to-four word
        target. The name alone is reported at 12% fewer replies."""
        checks = _checks(
            "Application for Software Engineer - Mohsen Bernaoui", SHIPPED,
            sender_name="Mohsen Bernaoui",
        )
        assert checks["subject length"] is False
        assert checks["name in subject"] is False

    def test_a_short_lowercase_subject_passes(self) -> None:
        checks = _checks("hiring", TIGHT, sender_name="Mohsen Bernaoui")
        assert checks["subject length"] is True
        assert checks["name in subject"] is True

    def test_the_tighter_message_scores_better(self) -> None:
        """The comparison that makes the panel worth having. Not a claim that
        one earns more replies - only that one matches the research and the
        other does not."""
        shipped = score("Application for Software Engineer - Mohsen Bernaoui", SHIPPED)
        tight = score("hiring", TIGHT)
        assert tight["score"] > shipped["score"]


class TestTheChecksThemselves:
    def test_a_false_re_on_a_first_message_is_flagged(self) -> None:
        """The one check here about honesty rather than performance, and it was
        true of this product: the follow-ups said "Re:" while carrying no
        threading headers at all."""
        assert _checks("Re: Application", TIGHT)["honest subject"] is False
        assert _checks("Application", TIGHT)["honest subject"] is True

    def test_a_re_on_a_follow_up_is_honest(self) -> None:
        """Follow-ups thread onto the message they continue now, so their "Re:"
        is accurate. Flagging it would have the linter arguing against the change
        that made it true - and would push you to remove the one thing telling
        the recipient's client these belong together."""
        assert _checks("Re: Application", TIGHT, step=1)["honest subject"] is True

    def test_a_monologue_is_flagged(self) -> None:
        body = "I am writing. I have attached my CV. I would be grateful. I thank you."
        assert _checks("s", body)["whose world"] is False

    def test_sales_vocabulary_is_flagged(self) -> None:
        assert _checks("s", "We leverage best-in-class synergy.")["plain language"] is False
        assert _checks("s", TIGHT)["plain language"] is True

    def test_a_short_message_is_not_scored_for_reading_level(self) -> None:
        """Grade level on eight words is arithmetic, not information."""
        assert reading_grade("Hello. Thanks.") == 0.0

    def test_plain_prose_reads_lower_than_dense_prose(self) -> None:
        plain = reading_grade("You may not be hiring. That is fine. I will be brief.")
        dense = reading_grade(
            "Notwithstanding the aforementioned considerations regarding "
            "organisational capacity, I am submitting my candidature for "
            "evaluation at your earliest convenience."
        )
        assert dense > plain

    @pytest.mark.parametrize("body", ["", "   ", "one two three"])
    def test_it_never_raises_on_a_thin_message(self, body: str) -> None:
        """An editor calls this on every keystroke's worth of half-written
        template. It must return a score, never an exception."""
        result = score("", body)
        assert 0.0 <= result["score"] <= 1.0

    def test_it_scores_and_never_decides(self) -> None:
        """The rule this module is written to. Nothing here returns a verdict, a
        block, or a rewrite - only counts and the figures behind them."""
        result = score("hiring", TIGHT)
        assert set(result) >= {"score", "passed", "total", "notes"}
        assert all("detail" in note for note in result["notes"])  # type: ignore[union-attr]
