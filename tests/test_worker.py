"""The send worker, against a fake SMTP server.

These exist because the previous suite had no test that sent anything twice, and
so never noticed that every follow-up violated the send-uniqueness index *after*
delivering the mail - rolling the bookkeeping back and re-sending the same
application once a minute, indefinitely.
"""

from __future__ import annotations

import contextlib
from datetime import date, datetime, timedelta
from email.message import EmailMessage

import pytest

from app import blocklist
from app.campaigns.materialize import settle_stale_claims
from app.db.models import (
    Campaign,
    CampaignSchedule,
    CampaignState,
    Followup,
    QueueEntry,
    QueueState,
    Recipient,
    RecipientStatus,
    Send,
    SendStatus,
    Source,
    Template,
    _now,
)
from app.notify import NotificationDispatcher
from app.notify.null import NullNotifier
from app.sending.scheduler import Worker
from app.sending.smtp_client import SendResult, SmtpAuthError, SmtpTransientError
from app.settings import get_settings


class FakeSmtp:
    """Records every message it is asked to deliver."""

    def __init__(self, fail_with: Exception | None = None, fail_times: int = 0) -> None:
        self.delivered: list[EmailMessage] = []
        self.fail_with = fail_with
        self.fail_times = fail_times

    def send(self, message: EmailMessage) -> SendResult:
        if self.fail_times > 0 and self.fail_with is not None:
            self.fail_times -= 1
            raise self.fail_with
        self.delivered.append(message)
        return SendResult(ok=True, response="250 accepted")

    def close(self) -> None:
        pass

    @property
    def recipients(self) -> list[str]:
        return [str(m["To"]) for m in self.delivered]


@pytest.fixture
def worker(app_db):  # type: ignore[no-untyped-def]
    settings = get_settings()
    settings.followup_enabled = True
    settings.followup_days = "7,21"
    settings.warmup_enabled = False
    settings.default_send_window = "00:00-23:59"
    settings.default_weekdays = "mon,tue,wed,thu,fri,sat,sun"
    w = Worker(settings, NotificationDispatcher(NullNotifier()))
    w.sender = FakeSmtp()  # type: ignore[assignment]
    return w


def _seed(session, *, emails=("rh@acmetel.com.tn",), dry_run=False):  # type: ignore[no-untyped-def]
    source = Source(filename="demo.pdf", sha256="x", kind="pdf")
    session.add(source)
    session.flush()
    template = session.query(Template).filter(Template.name == "en_initial").one()
    campaign = Campaign(
        name="test",
        template_id=template.id,
        state=CampaignState.QUEUED.value,
        dry_run=dry_run,
        approved_at=datetime.now(),
    )
    session.add(campaign)
    session.flush()
    session.add(
        CampaignSchedule(
            campaign_id=campaign.id,
            daily_quota=50,
            window_start="00:00",
            window_end="23:59",
            weekdays="mon,tue,wed,thu,fri,sat,sun",
            delay_seconds=30,
            batch_size=50,
        )
    )
    for position, email in enumerate(emails):
        local, domain = email.split("@")
        recipient = Recipient(
            email=email,
            source_id=source.id,
            domain=domain,
            local_part=local,
            quality="clean",
            status=RecipientStatus.QUEUED.value,
        )
        session.add(recipient)
        session.flush()
        session.add(
            QueueEntry(campaign_id=campaign.id, recipient_id=recipient.id, position=position)
        )
    session.flush()
    return campaign


class TestInitialSend:
    def test_sends_and_records_once(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            _seed(session)
        worker._tick()

        assert worker.sender.recipients == ["rh@acmetel.com.tn"]
        with app_db.session_scope() as session:
            sends = session.query(Send).all()
            assert len(sends) == 1
            assert sends[0].status == SendStatus.SENT.value
            assert sends[0].step == 0
            assert session.query(Recipient).one().status == RecipientStatus.SENT.value

    def test_schedules_follow_ups(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            _seed(session)
        worker._tick()
        with app_db.session_scope() as session:
            steps = sorted(f.step for f in session.query(Followup).all())
            assert steps == [1, 2]


class TestFollowUps:
    def test_a_follow_up_is_delivered_exactly_once(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """The regression that started this audit.

        The send-uniqueness index used to be keyed on ``recipient_id`` alone, so
        the follow-up's ``Send`` row collided with the initial one *after* the
        message had already gone out.  The transaction rolled back, ``sent_at``
        was cleared, and the next tick sent it again - once a minute, for ever.
        """
        with app_db.session_scope() as session:
            _seed(session)
        worker._tick()  # initial send, schedules follow-ups
        assert len(worker.sender.delivered) == 1

        # Make step 1 due, then let the worker run several times over.
        with app_db.session_scope() as session:
            campaign = session.query(Campaign).one()
            campaign.state = CampaignState.DONE.value
            session.query(Followup).filter(Followup.step == 1).one().due_at = (
                datetime.now() - timedelta(days=1)
            )

        for _ in range(5):
            worker._tick()

        assert len(worker.sender.delivered) == 2, "the follow-up must go out exactly once"
        assert worker.sender.recipients == ["rh@acmetel.com.tn"] * 2

        with app_db.session_scope() as session:
            sends = sorted(session.query(Send).all(), key=lambda s: s.step)
            assert [s.step for s in sends] == [0, 1]
            assert all(s.status == SendStatus.SENT.value for s in sends)
            followup = session.query(Followup).filter(Followup.step == 1).one()
            assert followup.sent_at is not None
            assert followup.cancelled_at is None

    def test_a_follow_up_keeps_the_subject_of_the_message_it_answers(  # type: ignore[no-untyped-def]
        self, app_db, worker
    ) -> None:
        """The reminder template is shared by every campaign, so its own subject
        would open a new conversation in the recipient's mailbox."""
        with app_db.session_scope() as session:
            _seed(session)
        worker._tick()
        opening = worker.sender.delivered[0]["Subject"]

        with app_db.session_scope() as session:
            session.query(Campaign).one().state = CampaignState.DONE.value
            session.query(Followup).filter(Followup.step == 1).one().due_at = (
                datetime.now() - timedelta(days=1)
            )
            for template in session.query(Template).filter(Template.step == 1):
                template.subject = "Re: something else"
        worker._tick()

        assert worker.sender.delivered[1]["Subject"] == f"Re: {opening}"

    def test_a_hand_scheduled_last_email_sends_with_one_reminder_configured(  # type: ignore[no-untyped-def]
        self, app_db, worker
    ) -> None:
        """``FOLLOWUP_DAYS=7`` schedules one reminder.  A step-2 row added by hand
        for an older contact must still go out."""
        worker.settings.followup_days = "7"
        with app_db.session_scope() as session:
            _seed(session)
        worker._tick()

        with app_db.session_scope() as session:
            assert [f.step for f in session.query(Followup)] == [1]
            session.query(Campaign).one().state = CampaignState.DONE.value
            session.add(
                Followup(
                    recipient_id=session.query(Followup).one().recipient_id,
                    step=2,
                    due_at=datetime.now() - timedelta(days=1),
                )
            )
        worker._tick()

        assert len(worker.sender.delivered) == 2
        with app_db.session_scope() as session:
            assert session.query(Followup).filter(Followup.step == 2).one().sent_at

    def test_the_blacklist_stops_a_follow_up(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """Blacklisting means never contacted - including by a follow-up that was
        scheduled before the address was blacklisted."""
        with app_db.session_scope() as session:
            _seed(session)
        worker._tick()

        with app_db.session_scope() as session:
            blocklist.add(session, "rh@acmetel.com.tn", reason="changed my mind")
            session.query(Campaign).one().state = CampaignState.DONE.value
            session.query(Followup).filter(Followup.step == 1).one().due_at = (
                datetime.now() - timedelta(days=1)
            )
        worker._tick()

        assert len(worker.sender.delivered) == 1, "no follow-up to a blacklisted address"
        with app_db.session_scope() as session:
            followup = session.query(Followup).filter(Followup.step == 1).one()
            # Cancelled either by the unreachable sweep (the blacklist marks the
            # recipient blocked) or by the send-time check. Both are correct;
            # what matters is that nothing was delivered.
            assert followup.cancelled_at is not None
            assert followup.cancel_reason

    def test_a_blacklisted_domain_stops_a_follow_up(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """Blocking a whole company covers everyone at it."""
        with app_db.session_scope() as session:
            _seed(session)
        worker._tick()

        with app_db.session_scope() as session:
            blocklist.add(session, "@acmetel.com.tn", reason="not hiring")
            session.query(Campaign).one().state = CampaignState.DONE.value
            session.query(Followup).filter(Followup.step == 1).one().due_at = (
                datetime.now() - timedelta(days=1)
            )
        worker._tick()

        assert len(worker.sender.delivered) == 1

    def test_a_transient_error_retries_rather_than_discarding(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            _seed(session)
        worker._tick()

        with app_db.session_scope() as session:
            session.query(Campaign).one().state = CampaignState.DONE.value
            session.query(Followup).filter(Followup.step == 1).one().due_at = (
                datetime.now() - timedelta(days=1)
            )

        worker.sender.fail_with = SmtpTransientError("451 try later")
        worker.sender.fail_times = 1
        worker._tick()  # fails transiently

        with app_db.session_scope() as session:
            followup = session.query(Followup).filter(Followup.step == 1).one()
            assert followup.cancelled_at is None, "one blip must not discard the follow-up"
            assert followup.sent_at is None, "the claim is released so it can retry"
            assert followup.attempts == 1

        worker._tick()  # succeeds
        assert len(worker.sender.delivered) == 2

    def test_an_auth_error_halts_instead_of_cancelling(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """A Gmail outage used to burn through every due follow-up, cancelling
        them one per tick with no alert."""
        with app_db.session_scope() as session:
            _seed(session)
        worker._tick()

        with app_db.session_scope() as session:
            session.query(Campaign).one().state = CampaignState.DONE.value
            session.query(Followup).filter(Followup.step == 1).one().due_at = (
                datetime.now() - timedelta(days=1)
            )

        worker.sender.fail_with = SmtpAuthError("535 bad credentials")
        worker.sender.fail_times = 10
        worker._tick()

        with app_db.session_scope() as session:
            followup = session.query(Followup).filter(Followup.step == 1).one()
            assert followup.cancelled_at is None, "credentials are not the follow-up's fault"
            assert followup.sent_at is None


class TestReContact:
    def test_a_deliberate_re_contact_is_delivered_and_recorded(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """Re-contact used to send the mail and then fail to record it.

        The send index was keyed on ``(recipient_id, step)`` and the re-contact
        reused step 0, so the insert conflicted; the SAVEPOINT swallowed it and
        the send-log silently lost a message that had really gone out.
        """
        with app_db.session_scope() as session:
            _seed(session)
        worker._tick()
        assert len(worker.sender.delivered) == 1

        # What POST /recipients/bulk with action=recontact does.
        with app_db.session_scope() as session:
            session.query(Recipient).one().status = RecipientStatus.NEW.value
            campaign = session.query(Campaign).one()
            campaign.state = CampaignState.QUEUED.value
            campaign.finished_at = None
            entry = session.query(QueueEntry).one()
            entry.state = QueueState.PENDING.value
            entry.processed_at = None

        worker._tick()

        assert len(worker.sender.delivered) == 2, "the re-contact must actually go out"
        with app_db.session_scope() as session:
            sends = sorted(
                session.query(Send).filter(Send.status == SendStatus.SENT.value).all(),
                key=lambda s: s.step,
            )
            assert [s.step for s in sends] == [0, 1], "both messages are on the log"

    def test_an_accidental_duplicate_is_still_impossible(self, app_db) -> None:  # type: ignore[no-untyped-def]
        from sqlalchemy.exc import IntegrityError

        with app_db.session_scope() as session:
            session.add(
                Recipient(
                    email="x@y.tn", domain="y.tn", local_part="x", quality="clean",
                    status=RecipientStatus.SENT.value,
                )
            )
            session.flush()
            rid = session.query(Recipient).one().id
            session.add(Send(recipient_id=rid, status=SendStatus.SENT.value, step=0))

        with pytest.raises(IntegrityError), app_db.session_scope() as session:
            session.add(Send(recipient_id=rid, status=SendStatus.SENT.value, step=0))


class TestStartDate:
    def test_a_campaign_scheduled_ahead_does_not_send_yet(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """The start date was validated, stored and shown in the plan preview,
        and never read by the worker - so a campaign dated for next week began
        sending the moment it was approved."""
        with app_db.session_scope() as session:
            campaign = _seed(session)
            campaign.schedule.start_date = date.today() + timedelta(days=3)

        worker._tick()
        assert worker.sender.delivered == [], "nothing goes out before the start date"

        with app_db.session_scope() as session:
            session.query(CampaignSchedule).one().start_date = date.today()
        worker._tick()
        assert len(worker.sender.delivered) == 1, "and it sends once the date arrives"


class TestDryRun:
    def test_leaves_recipient_status_untouched(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """A rehearsal must not strand the whole selection in ``queued``."""
        with app_db.session_scope() as session:
            _seed(session, dry_run=True)
        worker._tick()

        assert worker.sender.delivered == [], "a dry run sends nothing"
        with app_db.session_scope() as session:
            recipient = session.query(Recipient).one()
            assert recipient.status == RecipientStatus.QUEUED.value
            entry = session.query(QueueEntry).one()
            assert entry.state == QueueState.SKIPPED.value
            assert "dry run" in entry.note

    def test_previews_are_named_by_position_not_a_resettable_counter(
        self, app_db, worker
    ) -> None:  # type: ignore[no-untyped-def]
        with app_db.session_scope() as session:
            _seed(session, emails=("a@x.tn", "b@y.tn"), dry_run=True)
        worker._tick()
        worker._tick()

        settings = get_settings()
        files = sorted(p.name for p in (settings.preview_dir).rglob("*.eml"))
        assert files == ["0001.eml", "0002.eml"]


class TestACrashMidSendDoesNotResend:
    """The container is rebuilt while a campaign is sending.

    Everything in `_deliver` used to commit only when the tick's session_scope
    exited, so a process killed between Gmail accepting the message and the
    bookkeeping rolled the whole transaction back: the message sat in their
    inbox, the queue entry stayed `pending`, no `Send` row existed, and the next
    tick mailed the same company again. `one_send_per_recipient_step` could not
    help - it guards the send *record*, and there was no record to conflict with.

    The window is not theoretical: SMTP_TIMEOUT is 60s, the worker's shutdown
    waits 25, and Docker kills at 30.
    """

    class DiesAfterDelivering:
        """Gmail accepts the message, then the process is killed."""

        def __init__(self) -> None:
            self.delivered: list[str] = []

        def send(self, message):  # type: ignore[no-untyped-def]
            self.delivered.append(str(message["To"]))
            raise KeyboardInterrupt("process killed after delivery")

        def close(self) -> None:
            pass

    def test_the_claim_survives_the_rollback(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """The entry must not still be `pending` afterwards - that is what makes
        the next tick pick it up a second time."""
        killer = self.DiesAfterDelivering()
        worker.sender = killer
        with app_db.session_scope() as session:
            _seed(session, emails=("rh@acmetel.com.tn",))

        with contextlib.suppress(KeyboardInterrupt):
            worker._tick()

        assert killer.delivered == ["rh@acmetel.com.tn"], "the message never went out"
        with app_db.session_scope() as session:
            entry = session.query(QueueEntry).one()
            assert entry.state != QueueState.PENDING.value, (
                "the entry is still pending after the message was delivered - "
                "the next tick would send it again"
            )
            assert entry.state == QueueState.SENDING.value

    def test_the_next_tick_does_not_send_again(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """The whole point, stated directly."""
        killer = self.DiesAfterDelivering()
        worker.sender = killer
        with app_db.session_scope() as session:
            _seed(session, emails=("rh@acmetel.com.tn",))

        with contextlib.suppress(KeyboardInterrupt):
            worker._tick()

        # The process restarts: a fresh sender, and the lifespan sweep runs
        # before the worker does.
        survivor = FakeSmtp()
        worker.sender = survivor  # type: ignore[assignment]
        with app_db.session_scope() as session:
            settled = settle_stale_claims(session)
        assert settled == ["rh@acmetel.com.tn"]

        worker._tick()
        assert survivor.recipients == [], "the same company was mailed twice"

    def test_the_sweep_records_the_delivery_it_could_not_confirm(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """The `Send` row is what arms the duplicate guard, and the recipient
        status is what removes them from every future selection. Neither alone
        is enough."""
        worker.sender = self.DiesAfterDelivering()
        with app_db.session_scope() as session:
            _seed(session, emails=("rh@acmetel.com.tn",))
        with contextlib.suppress(KeyboardInterrupt):
            worker._tick()

        with app_db.session_scope() as session:
            settle_stale_claims(session)

        with app_db.session_scope() as session:
            send = session.query(Send).one()
            assert send.status == SendStatus.SENT.value
            assert "unconfirmed" in send.smtp_response
            assert session.query(Recipient).one().status == RecipientStatus.SENT.value
            assert session.query(QueueEntry).one().state == QueueState.SENT.value

    def test_a_transient_failure_still_releases_the_claim(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """A claim that is never released would strand the address for ever, so
        the failure paths have to put it back."""
        worker.sender = FakeSmtp(fail_with=SmtpTransientError("try later"), fail_times=1)
        with app_db.session_scope() as session:
            _seed(session, emails=("rh@acmetel.com.tn",))

        worker._tick()
        with app_db.session_scope() as session:
            entry = session.query(QueueEntry).one()
            assert entry.state == QueueState.PENDING.value, "the retry can never happen"
            assert entry.attempts == 1

        worker._tick()
        with app_db.session_scope() as session:
            assert session.query(QueueEntry).one().state == QueueState.SENT.value

    def test_nothing_stale_is_a_no_op(self, app_db) -> None:  # type: ignore[no-untyped-def]
        """The sweep runs on every boot, so the common case must be silent."""
        with app_db.session_scope() as session:
            _seed(session, emails=("rh@acmetel.com.tn",))
            assert settle_stale_claims(session) == []


class TestANotificationIsNotRepeated:
    """Three notifications fired on a condition that persists, and each re-sent
    on every wake: the daily cap every hour until midnight, a worker fault every
    sixty seconds, and a failing maintenance job on every run. A channel that
    repeats itself is one you stop reading.

    The clock here is `_now()`, the one the events are actually stamped with,
    not `datetime.now()`. They agree for most of the day and name different
    dates for one hour of it - between midnight in Africa/Tunis and midnight in
    the process timezone - during which "was this announced today?" compared two
    different days and answered no."""

    def test_the_daily_cap_is_announced_once_a_day(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """`_seconds_until_tomorrow` caps the sleep at an hour so a config change
        is noticed, so this branch is reached every hour until midnight."""
        sent: list[str] = []
        worker._notify_soon = lambda kind, text, severity=None: sent.append(kind)  # type: ignore[assignment]

        now = _now()
        with app_db.session_scope() as session:
            worker._announce_cap(session, now, "10/10")
            worker._announce_cap(session, now, "10/10")
            worker._announce_cap(session, now, "10/10")
        assert sent == ["cap.reached"], f"announced {len(sent)} times in one day"

    def test_a_new_day_announces_again(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        sent: list[str] = []
        worker._notify_soon = lambda kind, text, severity=None: sent.append(kind)  # type: ignore[assignment]

        with app_db.session_scope() as session:
            worker._announce_cap(session, _now(), "10/10")
        with app_db.session_scope() as session:
            worker._announce_cap(session, _now() + timedelta(days=1), "10/10")
        assert sent == ["cap.reached", "cap.reached"]

    def test_it_survives_a_restart(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """The date is read from the events table rather than held in memory, so
        a restart does not start the sequence again."""
        with app_db.session_scope() as session:
            worker._announce_cap(session, _now(), "10/10")

        fresh = Worker(worker.settings, NotificationDispatcher(NullNotifier()))
        sent: list[str] = []
        fresh._notify_soon = lambda kind, text, severity=None: sent.append(kind)  # type: ignore[assignment]
        with app_db.session_scope() as session:
            fresh._announce_cap(session, _now(), "10/10")
        assert sent == []


class TestTheCapSaysWhatTheDayProduced:
    """"Daily allowance reached - 10/10" said only that sending had stopped.

    It arrives once a day, at the moment there is nothing left to do until
    tomorrow, which makes it the one notification that should carry the day's
    figures - and it was the one carrying none.
    """

    def test_it_reports_the_day(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        sent: list[str] = []
        worker._notify_soon = lambda kind, text, severity=None: sent.append(text)  # type: ignore[assignment]
        with app_db.session_scope() as session:
            worker._announce_cap(session, _now(), "10/10")
        assert "Daily allowance reached - 10/10" in sent[0]
        assert "Today:" in sent[0] and "sent" in sent[0] and "bounced" in sent[0]

    def test_it_reports_the_replies_even_at_zero(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """Replies take days. A line that states the number honestly every
        evening is what stops a zero on day three reading as failure."""
        sent: list[str] = []
        worker._notify_soon = lambda kind, text, severity=None: sent.append(text)  # type: ignore[assignment]
        with app_db.session_scope() as session:
            worker._announce_cap(session, _now(), "10/10")
        assert "0 replies" in sent[0]

    def test_it_reports_how_far_through_the_campaign_is(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        from app.db.models import Campaign

        sent: list[str] = []
        worker._notify_soon = lambda kind, text, severity=None: sent.append(text)  # type: ignore[assignment]
        with app_db.session_scope() as session:
            campaign = Campaign(name="JAGOS", state="running")
            session.add(campaign)
            session.flush()
            worker._announce_cap(session, _now(), "10/10", campaign)
        assert "JAGOS" in sent[0] and "to go" in sent[0]

    def test_it_is_still_announced_only_once_a_day(self, app_db, worker) -> None:  # type: ignore[no-untyped-def]
        """The longer message must not have cost the dedup."""
        sent: list[str] = []
        worker._notify_soon = lambda kind, text, severity=None: sent.append(text)  # type: ignore[assignment]
        with app_db.session_scope() as session:
            for _ in range(3):
                worker._announce_cap(session, _now(), "10/10")
        assert len(sent) == 1
