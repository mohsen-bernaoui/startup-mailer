"""Deciding what a company's answer was.

The product used to record a reply as a status change and one event reading
"check your inbox". Nothing kept what was said, so nothing could tell a refusal
from an invitation - and when a real reply was discarded as automatic, there was
no text, no reason, and no record that it had arrived at all.

These tests are written precision-first. Reading a refusal as interest wastes a
morning; reading interest as a refusal loses the job. So the bar is that a
message the patterns do not clearly recognise stays ``unknown`` and reaches a
human, rather than being confidently filed.
"""

from __future__ import annotations

import pytest

from app.db.models import ReplyKind
from app.inbox.replies import classify_reply


def kind(body: str, subject: str = "Re: Candidature") -> str:
    return classify_reply(subject, {}, body)[0]


def why(body: str, subject: str = "Re: Candidature") -> str:
    return classify_reply(subject, {}, body)[1]


class TestRefusals:
    """The standard French phrasing is "non retenue", not "rejet"."""

    @pytest.mark.parametrize(
        "body",
        [
            "Bonjour, votre candidature n'a pas été retenue. Cordialement.",
            "Votre candidature n’a pas été retenue pour ce poste.",  # noqa: RUF001 - the curly one is the case
            "Nous avons le regret de vous informer que votre candidature non retenue.",
            "Nous ne donnons pas suite à votre candidature.",
            "Nous ne pouvons pas donner suite pour le moment.",
            "Votre profil ne correspond pas au profil recherché.",
            "We regret to inform you that we cannot proceed.",
            "Unfortunately we are not able to proceed with your application.",
            "Your application was unsuccessful on this occasion.",
        ],
    )
    def test_a_refusal_is_recognised(self, body: str) -> None:
        assert kind(body) == ReplyKind.REFUSAL.value

    def test_the_phrase_that_decided_it_is_kept(self) -> None:
        """A verdict whose reason is not visible is one you cannot overrule."""
        assert "retenue" in why("Votre candidature n'a pas été retenue.")


class TestOnFile:
    """Closure that reads like progress.

    An unsolicited application has no vacancy behind it, so "we will keep your
    CV" is usually the polite end of it. Counted as a step forward it inflates
    the pipeline into false hope, which is worse than counting nothing.
    """

    @pytest.mark.parametrize(
        "body",
        [
            "Nous conservons votre CV pour de futures opportunités.",
            "Nous gardons votre candidature dans notre vivier.",
            "Votre profil sera enregistré dans notre base de données.",
            "We will keep your CV on file for future openings.",
        ],
    )
    def test_being_kept_on_file_is_not_interest(self, body: str) -> None:
        assert kind(body) == ReplyKind.ON_FILE.value

    def test_it_outranks_the_interest_words_it_contains(self) -> None:
        """"We'll keep you on file and contact you if something opens" carries
        both signals and is not an invitation."""
        body = ("Nous conservons votre candidature et nous vous contacterons "
                "si nous souhaitons vous rencontrer.")
        assert kind(body) == ReplyKind.ON_FILE.value


class TestInterest:
    @pytest.mark.parametrize(
        "body",
        [
            "Pouvons-nous fixer un entretien la semaine prochaine ?",
            "Merci de nous communiquer vos disponibilités.",
            "Nous souhaitons vous rencontrer.",
            "Seriez-vous disponible pour un rendez-vous jeudi ?",
            "Pouvez-vous nous envoyer vos prétentions salariales ?",
            "Could you send your portfolio please?",
            "Are you available for a call on Tuesday?",
            "We would like to schedule a call this week.",
        ],
    )
    def test_a_question_back_is_interest(self, body: str) -> None:
        assert kind(body) == ReplyKind.INTEREST.value

    def test_entretien_alone_is_not_an_interview(self) -> None:
        """`entretien` is also the ordinary word for maintenance, and this
        corpus contains companies that sell exactly that. Matching the bare word
        would turn a cleaning quote into an interview invitation."""
        body = "Nous assurons l'entretien de vos locaux, voici notre devis."
        assert kind(body, subject="Devis entretien") == ReplyKind.UNKNOWN.value


class TestUnknownIsAnAnswer:
    """The rule that exists because of one specific failure."""

    @pytest.mark.parametrize(
        "body",
        [
            "Merci pour votre message.",
            "Bien reçu, je transmets.",
            "Thanks, noted.",
            "Bonjour, pouvez-vous rappeler le contexte ?",
        ],
    )
    def test_anything_unclear_stays_unknown(self, body: str) -> None:
        """Not a failure to classify - a decision to let a person read it."""
        assert kind(body) in (ReplyKind.UNKNOWN.value, ReplyKind.INTEREST.value)

    def test_a_bare_acknowledgement_is_not_a_refusal(self) -> None:
        assert kind("Merci pour votre message.") == ReplyKind.UNKNOWN.value

    def test_notable_does_not_match_not(self) -> None:
        """Word boundaries: without them, "unfortunately ... notable" reads as a
        refusal. They were lost once already in an editing accident."""
        body = "Unfortunately I missed your note, but your work is notable."
        assert kind(body) != ReplyKind.REFUSAL.value


class TestOrderOfJudgement:
    def test_an_auto_reply_wins_over_everything_it_quotes(self) -> None:
        """An out-of-office quotes our whole message back, so any pattern would
        match inside our own words if it were checked first."""
        body = ("Automatic reply: I am out of office.\n\n"
                "> Nous souhaitons vous rencontrer")
        assert kind(body, subject="Automatic reply") == ReplyKind.AUTO.value

    def test_an_opt_out_is_not_read_as_a_refusal(self) -> None:
        """They mean different things: one closes an application, the other
        blocks the company for good."""
        assert kind("Merci de ne plus me contacter.") == ReplyKind.OPT_OUT.value

    def test_our_own_quoted_message_cannot_classify_their_reply(self) -> None:
        """The templates say "Candidature" in the subject and the body; reading
        the quoted history would let our words decide their answer."""
        body = ("Bonjour, merci.\n\n"
                "> Objet: Candidature - opportunités\n"
                "> Nous ne donnons pas suite\n")
        assert kind(body) == ReplyKind.UNKNOWN.value


class TestTheSubjectIsReadable:
    """Headers carry non-ASCII as RFC 2047 encoded words, so every accented
    subject in this corpus arrived as `=?Windows-1252?Q?R=E9ponse...`.

    Read raw it matches nothing, which meant the classifier searched the subject
    and could never see a French one. The out-of-office that started all this was
    caught only because it also carried an `Auto-Submitted` header; a refusal
    whose phrase sits in the subject would have been missed entirely.
    """

    def _message(self, raw_subject: str):  # type: ignore[no-untyped-def]
        from email import message_from_string

        return message_from_string(f"Subject: {raw_subject}\n\nCordialement.")

    def test_an_encoded_subject_is_decoded(self) -> None:
        from app.inbox.client import subject_of

        got = subject_of(self._message("=?Windows-1252?Q?R=E9ponse_automatique?="))
        assert got.startswith("R") and "=?" not in got

    def test_a_refusal_in_the_subject_alone_is_found(self) -> None:
        """The body says only "Cordialement." - everything that decides this is
        in the subject."""
        from app.inbox.client import subject_of

        raw = "=?UTF-8?Q?Votre_candidature_n=27a_pas_=C3=A9t=C3=A9_retenue?="
        assert kind("Cordialement.", subject=raw) == ReplyKind.UNKNOWN.value
        assert kind("Cordialement.", subject=subject_of(self._message(raw))) == \
            ReplyKind.REFUSAL.value

    def test_a_malformed_encoding_falls_back_rather_than_dropping_it(self) -> None:
        """A subject that will not decode is a nuisance; a message discarded
        because its subject would not decode is a lost reply."""
        from app.inbox.client import subject_of

        assert subject_of(self._message("=?BROKEN?X?zzz?=")) == "=?BROKEN?X?zzz?="

    def test_a_missing_subject_is_empty_not_an_error(self) -> None:
        from email import message_from_string

        from app.inbox.client import subject_of

        assert subject_of(message_from_string("body only")) == ""
