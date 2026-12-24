"""The endless worker.

One long-lived task, started at application startup, that never exits on its
own.  With nothing to do it idles; with a campaign running it drips; outside the
send window or over the day's allowance it waits and re-checks.

Three properties matter more than throughput here:

* **It survives everything.** Any unexpected exception is caught, logged,
  notified and backed off from.  One malformed address must not take the worker
  down and leave a container that is up but doing nothing.
* **It resumes exactly.** Nothing that matters lives in memory. State is written
  to the database before each send, so ``docker restart`` mid-campaign picks up
  at the next unsent address, not the start.
* **It stops cleanly.** ``SIGTERM`` finishes the message in flight, commits, and
  closes the SMTP connection rather than abandoning a half-sent state.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import re
from dataclasses import replace
from datetime import date, datetime, timedelta
from email.utils import make_msgid
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import blocklist
from app.campaigns import service, summary
from app.db.engine import session_scope
from app.db.models import (
    Campaign,
    CampaignState,
    DomainCheck,
    Followup,
    QueueEntry,
    QueueState,
    Recipient,
    RecipientStatus,
    Send,
    SendStatus,
    Template,
)
from app.db.repositories import (
    DEBUG,
    blocked_share,
    bump_daily_counter,
    campaign_outcome,
    campaign_progress,
    domain_sends,
    due_followups,
    last_event,
    next_pending_entry,
    next_queued_campaign,
    next_send_step,
    recent_bounce_rate,
    record_event,
    running_campaign,
    send_stats,
    sending_days_before,
    sends_today,
    thread_of,
)
from app.logging import get_logger
from app.notify import NotificationDispatcher, Severity
from app.sending import followups, policy
from app.sending.broadcast import broadcaster
from app.sending.smtp_client import (
    GmailSender,
    SmtpAuthError,
    SmtpPermanentError,
    SmtpTransientError,
    build_message,
    write_preview,
)
from app.sending.templates import followup_template, render
from app.settings import Settings, parse_time

log = get_logger(__name__)

IDLE_SECONDS = 30
ERROR_BACKOFF_SECONDS = 60
MAX_ATTEMPTS = 3

#: The longest the worker ever sleeps between ticks, and therefore the longest it
#: can legitimately look dead.
#:
#: Both long waits - the day's allowance being spent and the send window being
#: shut - are capped at an hour so a config change is still noticed. The liveness
#: probe reads this to decide what counts as stuck; it used to derive its own
#: limit from the batch pause alone and landed on thirty minutes, so every day
#: the quota filled the probe called the worker dead half an hour later, returned
#: 503, and Docker restarted a container that was doing exactly what it should.
#: One definition, imported by the probe, so the two cannot drift apart again.
MAX_IDLE_SLEEP_SECONDS = 3600

#: The window the sustained bounce guard reads. A week, because that is roughly
#: how long a reputation signal takes to matter, and short enough that a list
#: fixed on Monday is not still being judged for it a month later.
SUSTAINED_WINDOW_DAYS = 7


_RE_PREFIX = re.compile(r"^(?:re|fwd|fw)\s*:\s*", re.IGNORECASE)


def _honest_subject(subject: str, parent: str) -> str:
    """Drop a leading ``Re:`` when there is no thread to join.

    The follow-up templates begin ``Re:`` because a follow-up normally *is* a
    reply to our own earlier message, and since sends started recording their
    ``Message-ID`` it threads properly and the prefix is true.

    It is not true for anyone written to before that column existed. Their
    initial send recorded no id, so ``thread_of`` has nothing to hand back, and
    the message goes out claiming to answer a conversation it cannot reference -
    which is the exact anti-pattern the threading work removed, and one both mail
    clients and spam filters read.

    One line of subject rather than a second template: the honest version of
    "Re: Application for X" is "Application for X", and a second message ten days
    later is a perfectly ordinary thing to send.
    """
    return subject if parent else _RE_PREFIX.sub("", subject, count=1)


def _first_template(session: Session, recipient_id: int) -> Template | None:
    """The template the first message to this person was built from."""
    return session.execute(
        select(Template)
        .join(Send, Send.template_id == Template.id)
        .where(Send.recipient_id == recipient_id, Send.step == 0)
        .order_by(Send.id)
        .limit(1)
    ).scalar()


class Worker:
    def __init__(self, settings: Settings, dispatcher: NotificationDispatcher) -> None:
        self.settings = settings
        self.dispatcher = dispatcher
        self.sender = GmailSender(settings)
        self.rng = random.Random()

        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        # Captured at start: _tick runs in a worker thread and needs an explicit
        # loop reference to hand work back to the event loop safely.
        self._loop: asyncio.AbstractEventLoop | None = None
        self._consecutive_failures = 0
        #: The fault already announced, so a repeating one is not re-sent every
        #: sixty seconds.  In memory on purpose: a restart is itself news, and
        #: re-announcing a fault that survived one is correct.
        self._notified_error = ""

        #: How far into the current batch the worker is, and when the batch
        #: pause ends.  Public because they were invisible: `_sent_in_batch` was
        #: private and never exposed, so a fifteen-minute wait between batches
        #: showed as a countdown with no explanation - and the "up next"
        #: projection, which models batch pacing correctly, started from zero
        #: every time and predicted the next send ninety seconds away while the
        #: worker was fifteen minutes from moving.
        self.sent_in_batch = 0
        self.batch_pause_until: datetime | None = None

        self.last_tick: datetime | None = None
        self.last_error: str = ""
        #: When the next message is expected.  Exposed so the dashboard can show
        #: a real countdown instead of guessing from the configured delay.
        self.next_send_at: datetime | None = None

    # --- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        if self._task is None:
            self._stop.clear()
            self._loop = asyncio.get_running_loop()
            self._task = asyncio.create_task(self.run(), name="send-worker")

    async def stop(self) -> None:
        """Ask the worker to finish what it is doing and exit."""
        self._stop.set()
        self._wake.set()
        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(self._task, timeout=25)
            if not self._task.done():
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
            self._task = None
        await asyncio.to_thread(self.sender.close)

    def wake(self) -> None:
        """Nudge the worker - a campaign was approved, or settings changed."""
        self._wake.set()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def run(self) -> None:
        log.info("worker.started")
        while not self._stop.is_set():
            try:
                delay = await asyncio.to_thread(self._tick)
                self.next_send_at = datetime.now() + timedelta(seconds=delay)
                # Recovery is worth exactly one message, and it re-arms the
                # fault notification for the next distinct error.
                if self._notified_error:
                    await self.dispatcher.notify(
                        "worker.recovered", "Send worker is working again", Severity.HIGH
                    )
                    self._notified_error = ""
                self.last_error = ""
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.exception("worker.tick_failed")
                # Once per distinct fault, not once per retry. The backoff is 60
                # seconds, so a worker stuck on one error sent the same message
                # every minute for as long as it lasted - which is how a channel
                # stops being read.
                if self.last_error != self._notified_error:
                    self._notified_error = self.last_error
                    await self.dispatcher.notify(
                        "worker.error", f"Send worker error: {self.last_error}", Severity.HIGH
                    )
                delay = ERROR_BACKOFF_SECONDS
            await self._sleep(delay)
        log.info("worker.stopped")

    async def _sleep(self, seconds: float) -> None:
        """Interruptible sleep - a wake or a stop cuts it short.

        Both events are waited on together rather than clearing ``_wake`` and
        waiting on it alone: doing that raced with ``stop()``, which sets the
        wake flag a moment before this method cleared it, so shutdown blocked
        until the 25-second timeout instead of returning at once.
        """
        if self._stop.is_set():
            return
        waiters = [
            asyncio.create_task(self._wake.wait()),
            asyncio.create_task(self._stop.wait()),
        ]
        try:
            await asyncio.wait(
                waiters, timeout=max(0.1, seconds), return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in waiters:
                task.cancel()
            for task in waiters:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._wake.clear()

    # --- one step ----------------------------------------------------------

    def _tick(self) -> float:
        """Do at most one unit of work.  Returns how long to sleep afterwards."""
        self.last_tick = datetime.now()
        with session_scope() as session:
            # Before either path, because it is the one question that applies to
            # both: is this *account* being refused? The bounce-rate guard below
            # asks whether a list is bad and answers by pausing the campaign
            # sending it, which is right and is campaign-shaped. A refused sender
            # is refused on every path, and the follow-up path had no guard at
            # all - it runs first, returns early, and never reaches `_process`.
            #
            # Deliberately *not* the sustained bounce rate. Follow-ups go to
            # addresses that accepted a message a week ago; they are the cheapest
            # way to pull a sustained rate back under its line, and gating them
            # on that rate freezes the list above it for ever. See
            # `reputation_verdict`.
            halt = self._halted(session)
            if halt:
                return IDLE_SECONDS

            # Follow-ups come first when any are due.  They used to run only
            # when no campaign existed at all, so with campaigns queued back to
            # back they never went out - and follow-ups are where most replies
            # come from.  They share the day's allowance rather than doubling it.
            if self._followups_due(session):
                delay = self._send_due_followup(session)
                if delay is not None:
                    return delay

            campaign = self._current_campaign(session)
            if campaign is None:
                return IDLE_SECONDS

            schedule = campaign.schedule
            if schedule is None:
                service.pause(session, campaign, "campaign has no schedule")
                return IDLE_SECONDS

            now = datetime.now(self.settings.timezone)

            # The schedule's start date used to be validated, stored and shown in
            # the plan preview - and never read here, so a campaign dated for
            # next week began sending the moment it was approved.
            if schedule.start_date is not None and now.date() < schedule.start_date:
                self.next_send_at = datetime.combine(
                    schedule.start_date, parse_time(schedule.window_start)
                )
                return _seconds_until(now, schedule.start_date)

            window = policy.in_send_window(
                now, schedule.window_start, schedule.window_end, schedule.weekdays
            )
            if not window:
                return policy.seconds_until_window(now, schedule.window_start, schedule.weekdays)

            allowance = policy.daily_allowance(
                campaign_quota=schedule.daily_quota,
                settings_cap=self.settings.daily_cap,
                sent_today=sends_today(session, now.date()),
                sending_day_index=policy.sending_day_index(
                    sending_days_before(session, now.date())
                ),
                warmup_enabled=self.settings.warmup_enabled,
            )
            if not allowance:
                self._announce_cap(session, now, allowance.reason, campaign)
                return _seconds_until_tomorrow(now)

            entry = next_pending_entry(session, campaign.id)
            if entry is None:
                service.finish(session, campaign)
                # The queue-entry counts alone could not report a bounce, a
                # reply, how long it ran or which message did better - none of
                # which `campaign_progress` knows about.
                self._notify_soon(
                    "campaign.finished",
                    summary.finished(campaign_outcome(session, campaign.id)),
                )
                self._publish({"type": "campaign.finished", "campaign_id": campaign.id})
                return IDLE_SECONDS

            return self._process(session, campaign, entry, schedule)

    def _followups_due(self, session: Session) -> bool:
        return bool(
            self.settings.followup_enabled and due_followups(session, datetime.now(), limit=1)
        )

    def _halted(self, session: Session) -> bool:
        """Stop everything while the account itself is being refused.

        Announced once a day rather than once a tick - the same shape
        `_warn_on_drift` uses, and for the same reason: a worker halted for an
        afternoon would otherwise say so every ninety seconds until the channel
        stopped being read.

        A running campaign is paused as well as halted, so the state on screen
        matches what is happening. The halt alone is in memory and a restart
        re-evaluates it; the pause is durable and needs a person, which is the
        right asymmetry for something this serious.
        """
        verdict = policy.reputation_verdict(
            self._consecutive_failures, *blocked_share(session, days=SUSTAINED_WINDOW_DAYS)
        )
        if not verdict:
            return False

        campaign = running_campaign(session)
        if campaign is not None:
            service.pause(session, campaign, verdict.reason)

        already = last_event(session, "sending.halted")
        if already is None or already.date() != datetime.now().date():
            record_event(
                session, "sending.halted", f"Sending halted: {verdict.reason}", level="high"
            )
            session.flush()
        return True

    def _send_due_followup(self, session: Session) -> float | None:
        """Send at most one due follow-up.

        Returns ``None`` when it declined to act, so the caller can fall through
        to campaign work rather than idling.
        """
        if not self.settings.followup_enabled:
            return None

        followups.cancel_for_unreachable(session)
        now = datetime.now(self.settings.timezone)

        window = policy.in_send_window(
            now,
            self.settings.default_send_window.split("-")[0],
            self.settings.default_send_window.split("-")[1],
            self.settings.default_weekdays,
        )
        if not window:
            # Outside the window, but a campaign might still have work to hand
            # back to (its own window may differ), so decline rather than idle.
            return None

        allowance = policy.daily_allowance(
            campaign_quota=self.settings.default_daily_quota,
            settings_cap=self.settings.daily_cap,
            sent_today=sends_today(session, now.date()),
            sending_day_index=policy.sending_day_index(sending_days_before(session, now.date())),
            warmup_enabled=self.settings.warmup_enabled,
        )
        if not allowance:
            return _seconds_until_tomorrow(now)

        due = due_followups(session, datetime.now(), limit=1)
        if not due:
            return None

        followup = due[0]
        recipient = session.get(Recipient, followup.recipient_id)
        template = followup_template(session, followup.step)
        if recipient is None or template is None:
            self._cancel_followup(session, followup, "recipient or template missing")
            return 1.0

        if recipient.status != RecipientStatus.SENT.value:
            # They replied, bounced or were blocked since this was scheduled.
            self._cancel_followup(session, followup, f"recipient is {recipient.status}")
            return 1.0

        # The same gate the campaign path uses.  Without this, an address added
        # to the blacklist after its first message still received every
        # follow-up - while the docs promise blacklisting means never contacted.
        blocked = policy.is_blocked_address(recipient.email, self.settings.gmail_user)
        entry = blocklist.find(session, recipient.email)
        if blocked or entry is not None:
            reason = blocked or (entry.describe() if entry else "blacklisted")
            self._cancel_followup(session, followup, reason)
            return 1.0

        first = _first_template(session, recipient.id)
        try:
            rendered = render(template, recipient.email, self.settings)
            opening = render(first, recipient.email, self.settings) if first else None
        except Exception as exc:
            self._cancel_followup(session, followup, f"template error: {exc}"[:64])
            log.warning("followup.template_error", template=template.name, error=str(exc))
            return ERROR_BACKOFF_SECONDS

        # The thread this follow-up continues. Its subject already begins "Re:";
        # until now nothing carried the headers that make that true, so the
        # recipient got a new conversation claiming to answer one that was not
        # there. Now it groups with the message it follows.
        token = make_msgid(domain=self.settings.gmail_user.split("@")[-1] or "localhost")
        parent, chain = thread_of(session, recipient.id)
        if parent and opening:
            # A follow-up template is shared by every campaign, and mail clients
            # open a new conversation when the subject changes, headers or not.
            rendered = replace(
                rendered, subject="Re: " + _RE_PREFIX.sub("", opening.subject, count=1)
            )
        message = build_message(
            to=recipient.email,
            subject=_honest_subject(rendered.subject, parent),
            body=rendered.body,
            settings=self.settings,
            # The CV the first message carried, not one chosen by the reminder's
            # own name: a reminder template is shared by every campaign.
            attachment=self._attachment(first.name if first else ""),
            message_id=token,
            in_reply_to=parent,
            references=chain,
        )

        # Claim the follow-up in its own committed transaction *before* the SMTP
        # call.  If the process dies between delivery and bookkeeping we lose one
        # follow-up, which is strictly better than the alternative: the previous
        # version staged everything and committed after, so an insert conflict
        # rolled `sent_at` back and re-sent the message every 60 seconds.
        followup.attempts += 1
        followup.sent_at = datetime.now()
        session.commit()

        try:
            self.sender.send(message)
        except SmtpAuthError as exc:
            # Not this follow-up's fault.  Release the claim, halt, and shout.
            followup.sent_at = None
            session.commit()
            record_event(
                session,
                "smtp.auth_failed",
                f"Gmail rejected the App Password - sending halted. {exc}",
                level="critical",
            )
            return IDLE_SECONDS
        except SmtpPermanentError as exc:
            recipient.status = RecipientStatus.BOUNCED.value
            self._cancel_followup(session, followup, f"permanent failure: {exc}"[:64])
            followups.cancel_for(session, recipient.id, "permanent SMTP failure")
            return 1.0
        except SmtpTransientError as exc:
            if followup.attempts >= MAX_ATTEMPTS:
                self._cancel_followup(session, followup, f"gave up: {exc}"[:64])
            else:
                # Release the claim so it is retried, rather than throwing the
                # follow-up away over one network blip.
                followup.sent_at = None
                session.commit()
            log.warning(
                "followup.transient", email=recipient.email, attempt=followup.attempts,
                error=str(exc),
            )
            return ERROR_BACKOFF_SECONDS

        # Allocated the same way the campaign path allocates it, not from
        # `followup.step`.
        #
        # `followup.step` is a *sequence position* - first follow-up or second -
        # and it repeats on every round. `sends.step` is a *message number* for
        # this recipient and must never repeat: `one_send_per_recipient_step`
        # enforces that. Recording a revived follow-up under step 1 again would
        # be rejected by the index after the mail had already gone out, which
        # lands on the `send.unrecorded` critical path.
        # The campaign that scheduled it, not `None`. `Followup.campaign_id` has
        # always carried this and the send row never copied it, so a follow-up
        # belonged to no campaign at all: its bounce counted against nothing, and
        # a reply to it - and follow-ups are where most replies come from, which
        # is why they run first above - could not be shown under the campaign
        # that earned it.
        #
        # This makes a campaign's `sent` include its own follow-ups, which is
        # what "how did this campaign do" should always have meant. Queue counts
        # are unaffected: `campaign_progress` reads `QueueEntry`, not `Send`.
        self._record_send(
            session,
            campaign=(
                session.get(Campaign, followup.campaign_id)
                if followup.campaign_id is not None
                else None
            ),
            recipient=recipient,
            template=template,
            status=SendStatus.SENT,
            response=f"follow-up {followup.step} sent",
            step=next_send_step(session, recipient.id),
            message_id=token,
        )
        bump_daily_counter(session, now.date())
        record_event(
            session,
            "followup.sent",
            f"Follow-up {followup.step} sent to {recipient.email}",
            payload={"email": recipient.email, "step": followup.step},
        )
        self._publish(
            {"type": "followup", "email": recipient.email, "step": followup.step,
             "campaign_id": followup.campaign_id}
        )
        return policy.next_delay_seconds(
            self.settings.default_delay_seconds, self.settings.jitter, self.rng
        )

    @staticmethod
    def _cancel_followup(session: Session, followup: Followup, reason: str) -> None:
        followup.cancelled_at = datetime.now()
        followup.sent_at = None
        followup.cancel_reason = reason[:64]
        session.flush()

    def _attachment(self, template_name: str) -> Path | None:
        """The CV, or ``None``.  ``is_file`` rather than ``exists`` because a
        missing bind-mount source makes Docker create a *directory* at that path,
        which passes an existence check and then fails when read."""
        path = self.settings.resume_for(template_name)
        return path if path.is_file() else None

    def _current_campaign(self, session: Session) -> Campaign | None:
        campaign = running_campaign(session)
        if campaign is not None:
            return campaign

        candidate = next_queued_campaign(session)
        if candidate is None:
            return None

        candidate.state = CampaignState.RUNNING.value
        try:
            session.flush()
        except IntegrityError:
            # The partial unique index refused a second running campaign; another
            # process won the race.  Correct outcome, nothing to do this tick.
            session.rollback()
            return None

        progress = campaign_progress(session, candidate.id)
        record_event(
            session,
            "campaign.started",
            f"Campaign #{candidate.id} '{candidate.name}' started - {progress['pending']} to send",
            payload={"campaign_id": candidate.id, **progress},
        )
        # Sent with a Message-ID we choose and record, so a reply to this exact
        # message can be recognised later and obeyed. Sent *now* rather than
        # queued, because the dispatcher coalesces: a digest carries one
        # Message-ID and several campaigns, and a reply to it could not say
        # which one it meant. Once per campaign, so bypassing the rate limiter
        # costs nothing.
        token = make_msgid(domain=self.settings.gmail_user.split("@")[-1] or "localhost")
        record_event(
            session,
            "notify.command_token",
            f"Campaign #{candidate.id} start notification can be replied to",
            payload={"campaign_id": candidate.id, "message_id": token},
        )
        self._notify_now(
            "campaign.started",
            f"Campaign #{candidate.id} '{candidate.name}' started - "
            f"{progress['pending']} recipients."
            + "\n\nReply 'pause' or 'stop' to this message to control it.",
            message_id=token,
        )
        return candidate

    def _process(
        self, session: Session, campaign: Campaign, entry: QueueEntry, schedule: Any
    ) -> float:
        recipient = session.get(Recipient, entry.recipient_id)
        if recipient is None:
            self._skip(session, entry, "recipient missing")
            return 1.0

        skip = self._skip_reason(session, campaign, recipient, schedule)
        if skip:
            self._skip(session, entry, skip)
            self._publish(
                {
                    "type": "skipped",
                    "email": recipient.email,
                    "reason": skip,
                    "campaign_id": campaign.id,
                }
            )
            return 1.0

        # The variant was chosen when the queue was built, so what you approved
        # is what goes out; the campaign template is only the fallback.
        template_id = entry.template_id or campaign.template_id
        template = session.get(Template, template_id) if template_id else None
        if template is None:
            service.pause(session, campaign, "template missing")
            return IDLE_SECONDS

        outcome = self._deliver(session, campaign, entry, recipient, template)
        if outcome in ("auth-failed", "template-error"):
            return IDLE_SECONDS

        # Only a real delivery may be judged by the bounce guard, and this is the
        # bug that taught it. A transient SMTP error - a connection that dropped,
        # a resolver that was not ready yet - records no send row and no event
        # and returned "transient", which fell through to the check below. The
        # guard then re-read the *existing* seven-day rate and paused the
        # campaign on it.
        #
        # That is how campaign 9 came to be paused at 09:11 one morning with a
        # reason quoting 10 bounces out of 159, when nothing had been sent since
        # the previous afternoon and nothing had bounced at all. The rate was
        # true and stale; the moment of asking was the accident. Every tick after
        # a failed connection was a fresh chance to trip an old number.
        #
        # A permanent failure still counts: the address really was refused, which
        # is exactly the kind of thing this rate is for.
        if outcome not in ("sent", "failed"):
            return self._pace(schedule)

        # Two windows, two questions. The hour catches a bad batch within
        # minutes; the week is the rate the account is actually judged on, and
        # nothing measured it - a list at a steady 8% would have run to the end.
        bounced, contacted = recent_bounce_rate(session)
        sustained = recent_bounce_rate(session, days=SUSTAINED_WINDOW_DAYS)
        verdict = policy.should_auto_pause(
            self._consecutive_failures, bounced, contacted, sustained=sustained
        )
        if verdict:
            # Recorded at high level; the maintenance bridge raises the alert.
            # The sustained pair travels with it so that alert can show the
            # numbers rather than recompute them a minute later - see
            # `service.pause`. The week is carried whichever check fired: it is
            # the rate the account is judged on either way, and the reason string
            # beside it names the one that actually tripped.
            #
            # `check` is the same fact in a form the auto-resume job can act on.
            # Without it, deciding whether a pause is one time can heal means
            # parsing English back out of `last_error`, and a pause it cannot
            # classify has to be treated as one it must not touch.
            service.pause(
                session,
                campaign,
                verdict.reason,
                {
                    "check": verdict.check,
                    "bounced": sustained[0],
                    "contacted": sustained[1],
                    "window_days": SUSTAINED_WINDOW_DAYS,
                    "hourly_bounced": bounced,
                    "hourly_contacted": contacted,
                },
            )
            return IDLE_SECONDS

        self._warn_on_drift(session, *sustained)

        return self._pace(schedule)

    def _skip_reason(
        self, session: Session, campaign: Campaign, recipient: Recipient, schedule: Any
    ) -> str:
        blocked = policy.is_blocked_address(recipient.email, self.settings.gmail_user)
        if blocked:
            return blocked
        # Final backstop: catches anything blacklisted after this queue was built.
        entry = blocklist.find(session, recipient.email)
        if entry is not None:
            return entry.describe()
        # And anything whose domain was found undeliverable after it was built.
        # Read from the recorded answer rather than resolved here: the send path
        # is not the place to wait on DNS, and a lookup that timed out mid-send
        # would have to be treated as "unknown" anyway. `is_(False)` and not a
        # falsy test - NULL means not known, and not known sends.
        dead = session.execute(
            select(DomainCheck.error).where(
                DomainCheck.domain == recipient.domain, DomainCheck.has_mx.is_(False)
            )
        ).scalars().first()
        if dead is not None:
            return f"cannot receive mail: {dead or 'no MX record'}"
        if recipient.status in (
            RecipientStatus.SENT.value,
            RecipientStatus.BOUNCED.value,
            RecipientStatus.REPLIED.value,
            RecipientStatus.BLOCKED.value,
        ):
            return f"already {recipient.status}"
        domain_cap = policy.per_domain_allowed(
            domain_sends(session, recipient.domain), schedule.per_domain_cap
        )
        if not domain_cap:
            return domain_cap.reason
        return ""

    def _deliver(
        self,
        session: Session,
        campaign: Campaign,
        entry: QueueEntry,
        recipient: Recipient,
        template: Template,
    ) -> str:
        # A broken template stops the campaign, not the worker: without this an
        # edit that introduces an unknown variable makes every tick raise and the
        # worker back off for ever.
        try:
            rendered = render(template, recipient.email, self.settings)
        except Exception as exc:
            # `service.pause` records a high-level event, and the maintenance
            # bridge turns that into an alert - notifying here too would send it
            # twice.
            service.pause(session, campaign, f"template {template.name} failed to render: {exc}")
            return "template-error"

        # Chosen here rather than left to `build_message` to invent, because it
        # has to be written down: a reply names the message it answers by this
        # id, and an id we never recorded is one no reply can be matched to.
        token = make_msgid(domain=self.settings.gmail_user.split("@")[-1] or "localhost")
        message = build_message(
            to=recipient.email,
            subject=rendered.subject,
            body=rendered.body,
            settings=self.settings,
            attachment=self._attachment(template.name),
            message_id=token,
        )
        entry.attempts += 1

        if campaign.dry_run:
            # Position-based naming, shared with the API and CLI, so a restart
            # cannot overwrite earlier output with a counter that reset to zero.
            path = write_preview(
                message, self.settings.preview_dir / f"campaign-{campaign.id}", entry.position + 1
            )
            self._settle(session, entry, QueueState.SKIPPED, f"dry run -> {path.name}")
            # Deliberately no recipient status change: a dry run must leave the
            # selection exactly as it found it, or one rehearsal strands every
            # address in `queued` forever.
            session.add(
                Send(
                    recipient_id=recipient.id,
                    campaign_id=campaign.id,
                    template_id=template.id,
                    status=SendStatus.SKIPPED.value,
                    smtp_response=f"dry run: {path}",
                )
            )
            self._publish(
                {"type": "preview", "email": recipient.email, "file": path.name,
                 "campaign_id": campaign.id}
            )
            return "dry-run"

        # Claim the entry in its own committed transaction *before* handing the
        # message to Gmail - the same protection `_send_due_followup` has always
        # had, and which this path never got.
        #
        # Everything here used to commit only when `_tick`'s session_scope
        # exited, so a process killed between delivery and bookkeeping rolled
        # the whole transaction back: the message sat in their inbox, the entry
        # stayed `pending`, no Send row existed, and the next tick mailed them
        # again. The unique index could not help - it guards the send *record*,
        # and there was no record to conflict with.
        #
        # The window is real, not theoretical: SMTP_TIMEOUT is 60s, the worker's
        # shutdown waits 25, and Docker kills at 30.
        self._settle(session, entry, QueueState.SENDING, "delivery in progress")
        session.commit()

        try:
            result = self.sender.send(message)
        except SmtpAuthError as exc:
            self._consecutive_failures += 1
            # Not this entry's fault: release the claim so it is retried once
            # the password is fixed, rather than stranding it.
            self._settle(session, entry, QueueState.PENDING, "released: SMTP auth failed")
            service.pause(session, campaign, str(exc))
            record_event(
                session,
                "smtp.auth_failed",
                f"Gmail rejected the App Password - sending halted. {exc}",
                level="critical",
            )
            return "auth-failed"
        except SmtpPermanentError as exc:
            self._consecutive_failures = 0  # the address is bad, not the connection
            self._record_send(
                session,
                campaign=campaign,
                recipient=recipient,
                template=template,
                status=SendStatus.FAILED,
                response=str(exc),
            )
            self._settle(session, entry, QueueState.FAILED, str(exc)[:200])
            recipient.status = RecipientStatus.BOUNCED.value
            followups.cancel_for(session, recipient.id, "permanent SMTP failure")
            self._publish(
                {"type": "failed", "email": recipient.email, "reason": str(exc)[:120],
                 "campaign_id": campaign.id}
            )
            return "failed"
        except SmtpTransientError as exc:
            self._consecutive_failures += 1
            if entry.attempts >= MAX_ATTEMPTS:
                self._record_send(
                    session,
                    campaign=campaign,
                    recipient=recipient,
                    template=template,
                    status=SendStatus.FAILED,
                    response=str(exc),
                )
                self._settle(session, entry, QueueState.FAILED, f"gave up: {exc}"[:200])
            else:
                # Release the claim so the retry can pick it up again.
                self._settle(
                    session, entry, QueueState.PENDING, f"attempt {entry.attempts}: {exc}"[:200]
                )
            # Written down, which it never was. A transient failure recorded no
            # send row, raised no event and only whispered to any console that
            # happened to be open - so when one of them paused a campaign by
            # falling through to the bounce guard, there was nothing left behind
            # to explain it and the pause looked like it came from nowhere.
            #
            # At DEBUG, so a flaky minute does not crowd the activity feed. The
            # escalation for a real outage is `_consecutive_failures`, which the
            # reputation check reads at the top of every tick.
            record_event(
                session,
                "send.transient",
                f"Delivery to {recipient.email} failed and will be retried: {exc}"[:200],
                level=DEBUG,
                payload={"email": recipient.email, "attempt": entry.attempts,
                         "campaign_id": campaign.id},
            )
            self._publish(
                {"type": "retry", "email": recipient.email, "attempt": entry.attempts,
                 "campaign_id": campaign.id}
            )
            return "transient"

        self._consecutive_failures = 0
        # A deliberate re-contact is a genuine second message, so it is recorded
        # under its own step.  Recording it as step 0 collided with the
        # duplicate guard, and the SAVEPOINT swallowed the conflict - the mail
        # went out and the send-log lost it.
        self._record_send(
            session,
            campaign=campaign,
            recipient=recipient,
            template=template,
            status=SendStatus.SENT,
            response=result.response,
            step=next_send_step(session, recipient.id),
            message_id=result.message_id or token,
        )
        self._settle(session, entry, QueueState.SENT, "")
        recipient.status = RecipientStatus.SENT.value
        bump_daily_counter(session, datetime.now(self.settings.timezone).date())
        followups.schedule_for(session, recipient.id, campaign.id, self.settings)
        self.sent_in_batch += 1
        self._publish(
            {"type": "sent", "email": recipient.email, "campaign_id": campaign.id,
             "at": datetime.now().isoformat(timespec="seconds")}
        )
        log.info("send.ok", email=recipient.email, campaign_id=campaign.id)
        return "sent"

    def _record_send(
        self,
        session: Session,
        *,
        campaign: Campaign | None,
        recipient: Recipient,
        template: Template,
        status: SendStatus,
        response: str,
        step: int = 0,
        message_id: str = "",
    ) -> None:
        """Write the send row, tolerating a duplicate without losing the rest.

        The insert runs inside a SAVEPOINT.  A plain ``session.rollback()`` here
        discarded the entire transaction - the queue-entry state, the daily
        counter, the recipient status - so a message that had genuinely been
        delivered could vanish from the log along with everything around it.

        ``message_id`` is what a reply will name when it answers this message.
        Empty on the rows that never reached a mailbox - a permanent SMTP
        failure, a message given up on after three attempts - because there is
        no message out there to answer.
        """
        savepoint = session.begin_nested()
        session.add(
            Send(
                recipient_id=recipient.id,
                campaign_id=campaign.id if campaign is not None else None,
                template_id=template.id,
                step=step,
                status=status.value,
                smtp_response=response[:2000],
                message_id=message_id[:998],
            )
        )
        try:
            savepoint.commit()
        except IntegrityError:
            # The guarantee held and only the duplicate row is discarded - but a
            # message really was delivered and is now unrecorded, and with steps
            # allocated properly this can no longer happen by design. Treat it as
            # the bug it would be rather than as routine.
            savepoint.rollback()
            log.error("send.duplicate_blocked", email=recipient.email, step=step)
            record_event(
                session,
                "send.unrecorded",
                f"A message to {recipient.email} was delivered but could not be "
                f"recorded (step {step} already exists). The send-log is incomplete.",
                level="critical",
            )

    @staticmethod
    def _settle(session: Session, entry: QueueEntry, state: QueueState, note: str) -> None:
        entry.state = state.value
        entry.note = note
        entry.processed_at = datetime.now()
        session.flush()

    def _skip(self, session: Session, entry: QueueEntry, reason: str) -> None:
        self._settle(session, entry, QueueState.SKIPPED, reason[:200])
        log.info("send.skipped", entry_id=entry.id, reason=reason)

    def _warn_on_drift(self, session: Session, bounced: int, contacted: int) -> None:
        """Say the list is degrading before it is bad enough to stop.

        The guard above pauses at 5%; the benchmarks put "look into this" nearer
        3%, so between the two there is a band where the right response is a
        sentence rather than a halt. Announced once a day, from the events table
        like `_announce_cap`, because a warning repeated every ninety seconds is
        a warning you learn to scroll past.
        """
        warning = policy.bounce_warning(bounced, contacted)
        if not warning:
            return
        already = last_event(session, "bounce.drifting")
        if already is not None and already.date() == datetime.now().date():
            return
        record_event(
            session, "bounce.drifting", warning, level="high",
            payload={"bounced": bounced, "contacted": contacted},
        )
        session.flush()

    def _pace(self, schedule: Any) -> float:
        """Delay before the next message, including the batch pause."""
        if self.sent_in_batch >= schedule.batch_size:
            self.sent_in_batch = 0
            pause = float(schedule.batch_pause_minutes * 60)
            self.batch_pause_until = datetime.now() + timedelta(seconds=pause)
            self._notify_soon("run.batch_done", f"Batch of {schedule.batch_size} sent")
            return pause
        self.batch_pause_until = None
        return policy.next_delay_seconds(schedule.delay_seconds, schedule.jitter, self.rng)

    # --- helpers -----------------------------------------------------------

    def _announce_cap(
        self,
        session: Session,
        now: datetime,
        reason: str,
        campaign: Campaign | None = None,
    ) -> None:
        """Say the day's allowance is used up - once, not on every wake.

        `_seconds_until_tomorrow` deliberately caps the sleep at an hour so a
        config change is noticed, which means this branch is reached again every
        hour until midnight. It notified each time, so hitting the cap at ten in
        the morning produced a dozen identical messages over the rest of the day.

        The date of the last announcement is read from the events table rather
        than held in memory, so a restart does not start the sequence again.
        """
        already = last_event(session, "cap.reached")
        if already is not None and already.date() == now.date():
            return

        text = self._cap_text(session, now, reason, campaign)
        record_event(
            session, "cap.reached", text, payload={"reason": reason}
        )
        session.flush()
        self._notify_soon("cap.reached", text, Severity.INFO)

    def _cap_text(
        self,
        session: Session,
        now: datetime,
        reason: str,
        campaign: Campaign | None = None,
    ) -> str:
        """What the day produced, and how far the campaign has left to go.

        "Daily allowance reached - 10/10" said only that sending had stopped. It
        arrives once a day, at the moment there is nothing more to do until
        tomorrow, which makes it the natural place for the day's figures - and it
        was the one notification carrying none.

        The reply count is deliberately here even when it is zero. Replies take
        days, and a line that reports the number honestly every evening is what
        stops a zero on day three reading as failure.
        """
        day = send_stats(session, days=1)
        lines = [f"Daily allowance reached - {reason}"]
        lines.append(
            f"Today: {day['sent_total']} sent, {day['bounced']} bounced, "
            f"{day['replied']} repl{'y' if day['replied'] == 1 else 'ies'}"
        )
        if campaign is not None:
            progress = campaign_progress(session, campaign.id)
            done = progress["sent"]
            total = progress["total"]
            lines.append(
                f"Campaign #{campaign.id} '{campaign.name}': {done} of {total} sent, "
                f"{progress['pending']} to go"
            )
        return ". ".join(lines) + "."

    def _notify_soon(self, kind: str, text: str, severity: Severity = Severity.INFO) -> None:
        """Queue a notification from the worker thread onto the event loop."""
        if self._loop is None:
            return
        with contextlib.suppress(RuntimeError):
            asyncio.run_coroutine_threadsafe(
                self.dispatcher.notify(kind, text, severity), self._loop
            )

    def _notify_now(self, kind: str, text: str, *, message_id: str = "") -> None:
        """Send immediately rather than through the coalescing queue.

        Only for a notification that must keep its own Message-ID, because that
        id is what a reply names.
        """
        if self._loop is None:
            return
        with contextlib.suppress(RuntimeError):
            asyncio.run_coroutine_threadsafe(
                self.dispatcher.send_now(kind, text, Severity.INFO, message_id),
                self._loop,
            )

    def _publish(self, payload: dict[str, Any]) -> None:
        """Fan out to connected browsers.  ``asyncio.Queue`` is not thread-safe,
        so the publish is marshalled back onto the loop."""
        if self._loop is None:
            return
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(broadcaster.publish, payload)


def _seconds_until(now: datetime, day: date) -> float:
    """Sleep until a scheduled start date, waking at least hourly so a change of
    plan is noticed."""
    target = datetime.combine(day, datetime.min.time(), now.tzinfo)
    return max(60.0, min((target - now).total_seconds(), 3600.0))


def _seconds_until_tomorrow(now: datetime) -> float:
    """Wait out the day, but wake at least hourly so a config change is noticed."""
    midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), now.tzinfo)
    return max(60.0, min((midnight - now).total_seconds(), 3600.0))


def today_in(settings: Settings) -> date:
    return datetime.now(settings.timezone).date()
