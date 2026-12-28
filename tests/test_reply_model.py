"""The second opinion on replies the rules leave unnamed."""

from __future__ import annotations

from functools import lru_cache

from replies_heldout import HELD_OUT

from app.analysis import reply_model
from app.analysis.reply_examples import EXAMPLES
from app.analysis.reply_model import MIN_PROBABILITY, ReplyModel, features
from app.db.models import (
    Recipient,
    RecipientStatus,
    Reply,
    ReplyKind,
    Send,
    SendStatus,
    Template,
)
from app.db.repositories import replies_received
from app.inbox.replies import classify_reply
from app.notify.compose import _what_came

TRIED = (0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 0.98)
UNNAMED_INVITATION = "Quelles sont vos prétentions salariales et votre préavis ?"


@lru_cache(maxsize=1)
def _left_out_in_turn() -> tuple[tuple[str, str, float], ...]:
    """(true kind, likeliest kind, probability) for each example, trained on all the others."""
    results = []
    for index, (kind, text) in enumerate(EXAMPLES):
        model = ReplyModel(EXAMPLES[:index] + EXAMPLES[index + 1 :])
        best, probability = max(model.probabilities(text).items(), key=lambda item: item[1])
        results.append((kind, best, probability))
    return tuple(results)


def _shown(threshold: float) -> list[tuple[str, str]]:
    return [
        (kind, best)
        for kind, best, probability in _left_out_in_turn()
        if best != "other" and probability >= threshold
    ]


class TestTheThreshold:
    def test_it_is_the_lowest_that_never_reads_an_invitation_as_a_refusal(self) -> None:
        safe = [t for t in TRIED if ("interest", "refusal") not in _shown(t)]

        assert min(safe) == MIN_PROBABILITY

    def test_what_it_shows_is_mostly_right(self) -> None:
        shown = _shown(MIN_PROBABILITY)

        assert len(shown) >= 50
        assert sum(kind == best for kind, best in shown) / len(shown) >= 0.85


class TestOnRepliesItWasNotTrainedOn:
    def test_the_rules_name_none_of_them(self) -> None:
        """The held-out replies are worded so that no rule matches, which is the only place
        the model is ever asked."""
        said = {
            classify_reply("Re: Candidature", {}, text)[0]
            for texts in HELD_OUT.values()
            for text in texts
        }

        assert said == {ReplyKind.UNKNOWN.value}

    def test_it_reads_most_and_gets_those_right(self) -> None:
        right = wrong = 0
        for kind, texts in HELD_OUT.items():
            for text in texts:
                guess = reply_model.guess(text)
                right += bool(guess) and guess == kind
                wrong += bool(guess) and guess != kind
        answers = sum(len(texts) for kind, texts in HELD_OUT.items() if kind != "other")

        assert wrong == 0
        assert right / answers >= 0.8

    def test_no_training_line_nearly_repeats_one(self) -> None:
        held = [set(features(text)) for texts in HELD_OUT.values() for text in texts]
        for _, example in EXAMPLES:
            mine = set(features(example))
            assert all(len(mine & theirs) / len(mine | theirs) < 0.3 for theirs in held), example


class TestWhatItReads:
    def test_case_and_accents_do_not_matter(self) -> None:
        assert features("Préavis REÇU") == features("preavis recu")

    def test_our_quoted_message_is_not_read(self) -> None:
        body = "Bien reçu.\n\nLe 3 mars, Sam a écrit :\n> " + UNNAMED_INVITATION

        assert reply_model.guess(body) == reply_model.guess("Bien reçu.")

    def test_nothing_typed_gives_no_reading(self) -> None:
        assert reply_model.guess("") == ""
        assert reply_model.guess("> " + UNNAMED_INVITATION) == ""


class TestInTheReplyList:
    def _reply(self, session, kind: str, body: str) -> Recipient:  # type: ignore[no-untyped-def]
        template = session.query(Template).filter(Template.name == "en_initial").one()
        recipient = Recipient(
            email="rh@societe.tn",
            domain="societe.tn",
            local_part="rh",
            quality="clean",
            status=RecipientStatus.REPLIED.value,
        )
        session.add(recipient)
        session.flush()
        send = Send(
            recipient_id=recipient.id,
            template_id=template.id,
            step=0,
            status=SendStatus.SENT.value,
        )
        session.add(send)
        session.flush()
        session.add(
            Reply(
                recipient_id=recipient.id,
                send_id=send.id,
                from_email=recipient.email,
                message_id="<theirs@societe.tn>",
                kind=kind,
                body=body,
            )
        )
        session.flush()
        return recipient

    def test_an_unnamed_reply_carries_a_guess_and_is_left_as_it_was(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            recipient = self._reply(session, ReplyKind.UNKNOWN.value, UNNAMED_INVITATION)
            [row] = replies_received(session)

            assert row["guess"] == ReplyKind.INTEREST.value
            assert row["kind"] == ReplyKind.UNKNOWN.value
            assert session.query(Reply).one().kind == ReplyKind.UNKNOWN.value
            assert recipient.status == RecipientStatus.REPLIED.value
        assert _what_came(row) == "maybe interest"

    def test_a_reply_the_rules_named_gets_no_guess(self, app_db) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            self._reply(session, ReplyKind.ON_FILE.value, UNNAMED_INVITATION)
            [row] = replies_received(session)

        assert row["guess"] == ""
        assert _what_came(row) == "on file"
