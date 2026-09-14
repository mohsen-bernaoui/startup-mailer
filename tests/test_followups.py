"""Follow-up scheduling across rounds.

Two defects used to cancel each other out here, which is why neither showed up.

``schedule_for`` matched on ``(recipient_id, step)`` alone, so a *cancelled*
follow-up counted as existing and blocked re-creation for ever: a deliberately
re-contacted address silently got no follow-ups again, with no error and no
event. And had that been fixed on its own, the revived follow-up would have been
recorded under ``sends.step`` 1 - which the recipient already had - so
``one_send_per_recipient_step`` would have rejected it *after the mail had gone
out*, landing on the ``send.unrecorded`` critical path.

Both halves are covered below, together.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.db.models import (
    Followup,
    Recipient,
    RecipientStatus,
    Send,
    SendStatus,
    Source,
    Template,
)
from app.db.repositories import next_send_step
from app.sending import followups
from app.settings import get_settings


@pytest.fixture
def recipient(app_db):  # type: ignore[no-untyped-def]
    with app_db.session_scope() as session:
        source = Source(filename="f.pdf", sha256="x", kind="pdf")
        session.add(source)
        session.flush()
        row = Recipient(
            email="rh@x.tn", source_id=source.id, domain="x.tn", local_part="rh",
            quality="clean", status=RecipientStatus.NEW.value,
        )
        session.add(row)
        session.flush()
        return row.id


def record_send(app_db, rid: int, note: str) -> int:  # type: ignore[no-untyped-def]
    """Mimic the worker: allocate the next step and write the send row."""
    with app_db.session_scope() as session:
        template = session.query(Template).first()
        step = next_send_step(session, rid)
        session.add(Send(
            recipient_id=rid, template_id=template.id, step=step,
            status=SendStatus.SENT.value, smtp_response=note,
        ))
        return step


def live_followups(app_db, rid: int) -> int:  # type: ignore[no-untyped-def]
    with app_db.session_scope() as session:
        return session.query(Followup).filter(
            Followup.recipient_id == rid,
            Followup.sent_at.is_(None),
            Followup.cancelled_at.is_(None),
        ).count()


class TestFirstRound:
    def test_a_send_schedules_the_configured_steps(self, app_db, recipient) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            assert followups.schedule_for(session, recipient, None, get_settings()) == 2
        assert live_followups(app_db, recipient) == 2

    def test_scheduling_twice_is_idempotent(self, app_db, recipient) -> None:  # type: ignore[no-untyped-def]
        """A live follow-up must not be re-dated by a second call."""
        with app_db.session_scope() as session:
            followups.schedule_for(session, recipient, None, get_settings())
        with app_db.session_scope() as session:
            assert followups.schedule_for(session, recipient, None, get_settings()) == 0
        assert live_followups(app_db, recipient) == 2

    def test_disabled_follow_ups_schedule_nothing(self, app_db, recipient, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        settings = get_settings()
        monkeypatch.setattr(settings, "followup_enabled", False)
        with app_db.session_scope() as session:
            assert followups.schedule_for(session, recipient, None, settings) == 0


class TestReContact:
    """The bug. A re-contacted address used to get no follow-ups, for ever."""

    def test_a_cancelled_follow_up_is_revived_on_re_contact(self, app_db, recipient) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            followups.schedule_for(session, recipient, None, get_settings())
        with app_db.session_scope() as session:
            followups.cancel_for(session, recipient, "replied")
        assert live_followups(app_db, recipient) == 0

        with app_db.session_scope() as session:
            assert followups.schedule_for(session, recipient, None, get_settings()) == 2
        assert live_followups(app_db, recipient) == 2, "the re-contact got no follow-ups"

    def test_a_sent_follow_up_is_revived_too(self, app_db, recipient) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            followups.schedule_for(session, recipient, None, get_settings())
        with app_db.session_scope() as session:
            session.query(Followup).filter_by(recipient_id=recipient, step=1).one().sent_at = (
                datetime.now()
            )
        with app_db.session_scope() as session:
            followups.schedule_for(session, recipient, None, get_settings())
        assert live_followups(app_db, recipient) == 2

    def test_reviving_resets_the_attempt_counter_and_reason(self, app_db, recipient) -> None:  # type: ignore[no-untyped-def]
        """A stale attempt count would make the new round give up early."""
        with app_db.session_scope() as session:
            followups.schedule_for(session, recipient, None, get_settings())
        with app_db.session_scope() as session:
            row = session.query(Followup).filter_by(recipient_id=recipient, step=1).one()
            row.attempts = 3
            row.cancelled_at = datetime.now()
            row.cancel_reason = "replied"
        with app_db.session_scope() as session:
            followups.schedule_for(session, recipient, None, get_settings())
        with app_db.session_scope() as session:
            row = session.query(Followup).filter_by(recipient_id=recipient, step=1).one()
            assert row.attempts == 0
            assert row.cancel_reason == ""
            assert row.cancelled_at is None

    def test_the_revived_due_date_is_measured_from_now(self, app_db, recipient) -> None:  # type: ignore[no-untyped-def]
        """Not from the original send, or it would be due immediately."""
        with app_db.session_scope() as session:
            followups.schedule_for(
                session, recipient, None, get_settings(),
                now=datetime.now() - timedelta(days=60),
            )
        with app_db.session_scope() as session:
            followups.cancel_for(session, recipient, "replied")
        with app_db.session_scope() as session:
            followups.schedule_for(session, recipient, None, get_settings())
        with app_db.session_scope() as session:
            row = session.query(Followup).filter_by(recipient_id=recipient, step=1).one()
            assert row.due_at > datetime.now() + timedelta(days=6)


class TestSendStepsNeverCollide:
    """The coupled half. `followup.step` repeats every round; `sends.step` must
    not, because `one_send_per_recipient_step` enforces uniqueness."""

    def test_a_full_two_round_cycle_allocates_distinct_steps(self, app_db, recipient) -> None:  # type: ignore[no-untyped-def]
        steps = [record_send(app_db, recipient, "initial")]
        with app_db.session_scope() as session:
            followups.schedule_for(session, recipient, None, get_settings())
        steps.append(record_send(app_db, recipient, "follow-up 1"))

        with app_db.session_scope() as session:
            followups.cancel_for(session, recipient, "replied")

        steps.append(record_send(app_db, recipient, "re-contact"))
        with app_db.session_scope() as session:
            followups.schedule_for(session, recipient, None, get_settings())
        steps.append(record_send(app_db, recipient, "follow-up 1, round 2"))
        steps.append(record_send(app_db, recipient, "follow-up 2, round 2"))

        assert steps == [0, 1, 2, 3, 4]
        assert len(steps) == len(set(steps)), "a send step repeated; the index would reject it"

    def test_the_worker_records_follow_ups_under_an_allocated_step(self) -> None:
        """Guards the fix directly: reading `followup.step` here is what caused
        the collision, so the source must not do it."""
        from pathlib import Path

        source = (Path(__file__).resolve().parent.parent
                  / "app" / "sending" / "scheduler.py").read_text(encoding="utf-8")
        assert "step=followup.step" not in source
        assert "step=next_send_step(session, recipient.id)" in source


class TestAReIsOnlyTrueWhenThereIsAThread:
    """The follow-up subjects begin "Re:", and for most of this product's life
    nothing carried the headers that made that true.

    Threading was added once sends began recording their `Message-ID`. It cannot
    work for anyone written to before that column existed: their initial send
    recorded no id, `thread_of` has nothing to return, and the follow-up goes out
    claiming to answer a conversation it cannot reference.

    That is not hypothetical. Every one of the 161 initial sends in the live
    database predates the column, so the first batch of follow-ups after it
    shipped was still the anti-pattern the threading work removed.
    """

    def test_it_keeps_the_prefix_when_there_is_something_to_answer(self) -> None:
        from app.sending.scheduler import _honest_subject

        assert _honest_subject(
            "Re: Application for X", "<initial@mailer.test>"
        ) == "Re: Application for X"

    def test_it_drops_the_prefix_when_there_is_not(self) -> None:
        """The honest version of "Re: Application for X" is "Application for X",
        and a second message ten days later is an ordinary thing to send."""
        from app.sending.scheduler import _honest_subject

        assert _honest_subject("Re: Application for X", "") == "Application for X"

    @pytest.mark.parametrize("written", ["Re: ", "RE: ", "re:", "Fwd: ", "FW: "])
    def test_it_recognises_the_prefix_however_it_was_typed(self, written: str) -> None:
        from app.sending.scheduler import _honest_subject

        assert _honest_subject(f"{written}Application", "") == "Application"

    def test_it_only_strips_the_leading_one(self) -> None:
        """"Re:" inside a subject is part of the subject. Stripping every
        occurrence would rewrite the message rather than correct a claim."""
        from app.sending.scheduler import _honest_subject

        assert _honest_subject("Re: Re: Application", "") == "Re: Application"
        assert _honest_subject("Application: re: hiring", "") == "Application: re: hiring"

    def test_a_subject_with_no_prefix_is_untouched(self) -> None:
        from app.sending.scheduler import _honest_subject

        assert _honest_subject("Application for X", "") == "Application for X"

    def test_the_send_path_uses_it(self) -> None:
        """Asserted against the source, because the alternative is a full SMTP
        round trip to prove one argument is wired up."""
        from pathlib import Path

        source = (Path(__file__).resolve().parent.parent
                  / "app" / "sending" / "scheduler.py").read_text(encoding="utf-8")
        assert "subject=_honest_subject(rendered.subject, parent)" in source
