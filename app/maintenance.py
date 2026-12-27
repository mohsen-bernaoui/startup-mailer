"""Background jobs that keep a long-running deployment honest.

Everything here runs on one supervisor task alongside the send worker: inbox
scanning, the morning digest, and nightly backups.  Each job is wrapped so a
failure in one never stops the others or the worker.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import shutil
import sqlite3
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.campaigns import service, summary
from app.campaigns.summary import RESULTS_AFTER_DAYS
from app.db.engine import session_scope
from app.db.models import Campaign, CampaignState, Event
from app.db.repositories import (
    MAX_NOTIFY_ATTEMPTS,
    bounce_forecast,
    campaign_outcome,
    last_event,
    recent_bounce_rate,
    record_event,
    send_stats,
)
from app.inbox.bounces import BounceReport, scan_bounces
from app.inbox.commands import CommandReport, scan_commands
from app.inbox.replies import ReplyReport, scan_replies
from app.logging import get_logger
from app.notify import NotificationDispatcher, Severity, compose
from app.notify.render import Message
from app.sending import deliverability
from app.sending.deliverability import SweepReport
from app.settings import Settings

log = get_logger(__name__)

#: A bounce burst means the list is bad, and continuing digs the hole deeper.
BOUNCE_SPIKE_THRESHOLD = 10

#: Local hour for the daily summary.
DIGEST_HOUR = 9

#: Events announced per pass; the dispatcher coalesces beyond this anyway.
EVENT_ALERT_BATCH = 20


@dataclass(slots=True)
class Job:
    name: str
    interval: timedelta
    run: Callable[[], Awaitable[None]]
    next_run: datetime


class Maintenance:
    def __init__(self, settings: Settings, dispatcher: NotificationDispatcher) -> None:
        self.settings = settings
        self.dispatcher = dispatcher
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._last_digest: date | None = None
        #: The fault already announced for each job, so one that keeps failing
        #: is reported once rather than on every run.
        self._notified_faults: dict[str, str] = {}

    async def start(self) -> None:
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="maintenance")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def _jobs(self) -> list[Job]:
        now = datetime.now()
        return [
            Job(
                "bounce-scan",
                timedelta(minutes=self.settings.bounce_scan_interval_minutes),
                self.run_bounce_scan,
                now + timedelta(minutes=2),
            ),
            Job(
                "reply-scan",
                timedelta(minutes=self.settings.reply_scan_interval_minutes),
                self.run_reply_scan,
                now + timedelta(minutes=1),
            ),
            Job("event-alerts", timedelta(seconds=60), self.drain_event_alerts, now),
            # Frequent, because the whole point is reacting from a phone: a
            # five-minute wait to pause a campaign is a long time when you have
            # just realised something is wrong.
            Job(
                "mail-commands",
                timedelta(minutes=2),
                self.run_command_scan,
                now + timedelta(seconds=90),
            ),
            # Starts a minute in, so a fresh deployment sweeps the corpus at
            # once rather than waiting three hours to find out which domains
            # cannot receive mail.
            Job(
                "domain-check",
                timedelta(hours=self.settings.domain_check_interval_hours),
                self.run_domain_check,
                now + timedelta(minutes=1),
            ),
            Job("daily-digest", timedelta(minutes=15), self.maybe_send_digest, now),
            Job("backup", timedelta(hours=6), self.run_backup, now + timedelta(minutes=10)),
            # Hourly is ample for something that fires once, seven days after a
            # campaign ends.
            Job(
                "campaign-results",
                timedelta(hours=1),
                self.send_campaign_results,
                now + timedelta(minutes=3),
            ),
            # Here rather than in the worker, which never sees a paused campaign:
            # `_current_campaign` returns running-or-queued only, so nothing in
            # the send loop would ever look at one again.
            #
            # Every ten minutes, not hourly, and the interval is load-bearing.
            #
            # The block lifts at a moment rather than on a date, and it is a
            # *window* rather than a state: aging out drops clean sends as
            # readily as bounces, so once a quiet day leaves, the denominator can
            # shrink faster than the numerator and the rate climbs back over.
            # `bounce_forecast` reports both ends for that reason. How long the
            # opening lasts depends entirely on how the sends are spread - on the
            # corpus this was written against it is about a day, but a batch of
            # bounces followed closely by clean sends closes it in minutes.
            #
            # Missing it means waiting for the next one, which can be days. Ten
            # minutes is cheap insurance: one query for paused campaigns, and an
            # immediate return when there are none.
            Job(
                "auto-resume",
                timedelta(minutes=10),
                self.run_auto_resume,
                now + timedelta(minutes=5),
            ),
        ]

    async def _run(self) -> None:
        jobs = self._jobs()
        log.info("maintenance.started", jobs=[j.name for j in jobs])
        while not self._stop.is_set():
            now = datetime.now()
            for job in jobs:
                if now < job.next_run:
                    continue
                job.next_run = now + job.interval
                try:
                    await job.run()
                except Exception as exc:
                    log.exception("maintenance.job_failed", job=job.name)
                    # Once per distinct fault per job. `event-alerts` runs every
                    # sixty seconds, so a job failing persistently sent the same
                    # message every minute until somebody noticed - and the way
                    # anyone notices a channel like that is by muting it.
                    fault = f"{type(exc).__name__}: {exc}"
                    if self._notified_faults.get(job.name) != fault:
                        self._notified_faults[job.name] = fault
                        await self.dispatcher.notify(
                            "maintenance.error", f"{job.name} failed: {exc}", Severity.HIGH
                        )
                else:
                    if self._notified_faults.pop(job.name, None):
                        await self.dispatcher.notify(
                            "maintenance.recovered", f"{job.name} is working again", Severity.HIGH
                        )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=30)

    # --- jobs --------------------------------------------------------------

    async def run_bounce_scan(self) -> None:
        if not self.settings.imap_enabled:
            return
        report = await asyncio.to_thread(self._bounce_scan)
        count = len(report.permanent)
        if count:
            severity = Severity.HIGH if count >= BOUNCE_SPIKE_THRESHOLD else Severity.INFO
            text = (
                f"{count} bounces detected - list quality problem"
                if severity is Severity.HIGH
                else f"{count} address(es) marked dead after bouncing"
            )
            await self.dispatcher.notify("bounce.detected", text, severity)

    def _bounce_scan(self) -> BounceReport:
        with session_scope() as session:
            return scan_bounces(session, self.settings)

    async def run_reply_scan(self) -> None:
        if not self.settings.imap_enabled:
            return
        report = await asyncio.to_thread(self._reply_scan)
        for address in report.replies:
            await self.dispatcher.notify(
                "reply.received", f"Reply from {address} - check your inbox", Severity.HIGH
            )
        if report.opt_outs:
            await self.dispatcher.notify(
                "optout.received",
                f"{len(report.opt_outs)} recipient(s) asked not to be contacted again",
            )

    def _reply_scan(self) -> ReplyReport:
        with session_scope() as session:
            return scan_replies(session, self.settings)

    async def run_command_scan(self) -> None:
        """Obey pause/stop replied to a campaign notification."""
        if not self.settings.imap_enabled:
            return
        report = await asyncio.to_thread(self._command_scan)
        for applied in report.applied:
            await self.dispatcher.notify(
                "command.applied",
                f"Campaign #{applied['campaign_id']} {applied['command']}d, "
                "as you asked by email",
                Severity.HIGH,
            )

    def _command_scan(self) -> CommandReport:
        with session_scope() as session:
            return scan_commands(session, self.settings)

    async def run_domain_check(self) -> None:
        """Ask DNS which domains can receive mail, and settle the ones that cannot.

        In a thread like the other scans: the first sweep of a fresh corpus is
        four thousand lookups, and the maintenance loop runs its jobs one after
        another - a long job here would delay every other one.
        """
        report = await asyncio.to_thread(self._domain_check)
        if report.dead or report.skipped_entries:
            await self.dispatcher.notify(
                "domains.checked", report.summary(), Severity.INFO
            )

    def _domain_check(self) -> SweepReport:
        with session_scope() as session:
            report = deliverability.sweep(session)
            if report.checked:
                record_event(
                    session,
                    "domains.checked",
                    report.summary(),
                    payload={
                        "checked": report.checked,
                        "dead": report.dead,
                        "unknown": report.unknown,
                        "skipped": report.skipped_entries,
                    },
                )
            return report

    async def drain_event_alerts(self) -> None:
        """Send anything important that was recorded but never announced.

        ``record_event`` only wrote to the database; the worker separately called
        the dispatcher.  So events raised from the API - the kill switch
        (critical), a campaign pausing itself (high) - reached the events table
        and nothing else.  ``Event.notified`` existed for this and was never used.

        Only ``high`` and ``critical`` are claimed, which is what decides whether
        a pause reaches you: ``service.pause`` records ``high`` when the campaign
        stopped *itself* (bounce spike, SMTP auth failure, template error) and
        ``info`` when you paused it by hand.  A message telling you what you just
        did is the noise that trains you to ignore the channel.
        """
        pending = await asyncio.to_thread(self._pending_event_alerts)
        if not pending:
            return

        ids = [event_id for event_id, _, _, _ in pending]
        lines = [message for _, _, message, _ in pending]
        severity = (
            Severity.CRITICAL
            if any(level == "critical" for _, _, _, level in pending)
            else Severity.HIGH
        )
        # Coalesced here rather than left to the dispatcher's queue, because the
        # answer has to come back: these ids are marked delivered only if it
        # actually went out.
        kind = pending[0][1] if len(pending) == 1 else "digest"

        # A pause on its own is composed properly.  Everything else - and any
        # coalesced batch - keeps the plain body it has always had; a digest has
        # no single subject worth writing, which is a separate problem from this
        # one.
        composed = (
            await asyncio.to_thread(self._composed_pause, ids[0])
            if len(pending) == 1 and kind == "campaign.paused"
            else None
        )
        outcome = await self.dispatcher.deliver(
            kind,
            composed.text if composed else "\n".join(lines),
            severity,
            subject=composed.subject if composed else "",
            html=composed.html if composed else "",
        )
        await asyncio.to_thread(self._settle_event_alerts, ids, outcome)

    def _composed_pause(self, event_id: int) -> Message | None:
        """The pause alert, written rather than truncated.

        Read back from the payload the pause wrote rather than recomputed here:
        a rate measured a minute after the decision is a different number from
        the one that made it, and two accounts of the same pause is exactly the
        drift this codebase keeps designing out.

        ``None`` for anything the payload cannot support - an older event from
        before the facts were recorded, or a pause with no campaign behind it.
        The caller then sends what it always sent, which is the point of doing
        this defensively: a missing figure must not cost you the alert.
        """
        with session_scope() as session:
            event = session.get(Event, event_id)
            if event is None:
                return None
            payload = event.payload or {}
            campaign_id = payload.get("campaign_id")
            contacted = payload.get("contacted")
            if campaign_id is None or not contacted:
                return None
            campaign = session.get(Campaign, campaign_id)
            if campaign is None:
                return None
            hourly = payload.get("hourly_contacted")
            forecast = bounce_forecast(session)
            return compose.campaign_paused(
                campaign_id=campaign.id,
                name=campaign.name,
                reason=campaign.last_error or event.message,
                bounced=int(payload.get("bounced", 0)),
                contacted=int(contacted),
                window_days=int(payload.get("window_days", 7)),
                check=str(payload.get("check", "")),
                hourly=(
                    (int(payload.get("hourly_bounced", 0)), int(hourly))
                    if hourly
                    else None
                ),
                # Answered from the forecast rather than left hanging: "when does
                # this end" is the first thing the alert makes you ask, and until
                # now the message could not say.
                clears_at=forecast["clears_at"] or "",
                auto_resume=self.settings.auto_resume_enabled,
            )

    def _pending_event_alerts(self) -> list[tuple[int, str, str, str]]:
        """Alerts still owed to you, oldest first.

        Read without being marked.  Claiming before delivering is what lost the
        one alert that mattered: the reply scan could not reach the mailbox, the
        message saying so went over SMTP, SMTP needed the same DNS that had just
        failed, and the event was already stamped notified.
        """
        with session_scope() as session:
            events = list(
                session.execute(
                    select(Event)
                    .where(
                        Event.notified.is_(False),
                        Event.level.in_(("high", "critical")),
                        Event.notify_attempts < MAX_NOTIFY_ATTEMPTS,
                    )
                    .order_by(Event.id)
                    .limit(EVENT_ALERT_BATCH)
                ).scalars()
            )
            return [(e.id, e.kind, e.message, e.level) for e in events]

    def _settle_event_alerts(self, ids: list[int], outcome: str) -> None:
        """Record what became of an attempt.

        ``quiet`` costs nothing: the events stay pending and go out when the
        window opens, and a night of holding must not spend the five tries a
        real failure gets.
        """
        if outcome == "quiet":
            return
        with session_scope() as session:
            events = list(
                session.execute(select(Event).where(Event.id.in_(ids))).scalars()
            )
            for event in events:
                if outcome == "sent":
                    event.notified = True
                    continue
                event.notify_attempts += 1
                if event.notify_attempts < MAX_NOTIFY_ATTEMPTS:
                    continue
                # Given up on. Recorded at `info` on purpose: a `high` event
                # about failing to send `high` events would re-enter the queue
                # it has just fallen out of, and fail, and record another.
                record_event(
                    session,
                    "notify.undelivered",
                    f"Could not deliver an alert after {MAX_NOTIFY_ATTEMPTS} attempts: "
                    f"{event.message[:120]}",
                    payload={"event_id": event.id, "kind": event.kind},
                )
                log.warning(
                    "notify.undelivered", event_id=event.id, kind=event.kind
                )

    async def run_auto_resume(self) -> None:
        """Start a campaign the bounce guard stopped, once the rate has come back.

        The pause is the point of the guard and this must not weaken it, so the
        gate is a **positive list**: it resumes a campaign only when it can say
        affirmatively that this pause was a bounce pause and that the bounce rate
        is now good on real evidence. Anything it cannot classify - including
        every pause recorded before the payload carried ``check`` - stays paused,
        which is the safe direction for a rule about sending mail unattended.

        What it will never clear, and why:

        * **A pause you made.** It has no reason and no ``check``; you stopped it
          and only you know when that ends.
        * **A failure pause.** Five consecutive send failures means the
          *infrastructure* is broken, not the list. Resuming into a refused SMTP
          connection spends an attempt and pauses again.
        * **A template that will not render, or a rejected app password.**
          Neither is something time repairs.

        Announced at ``high`` like the pause was. Sending restarting on its own
        is at least as worth knowing as sending stopping.
        """
        if not self.settings.auto_resume_enabled:
            return
        await asyncio.to_thread(self._try_auto_resume)

    def _try_auto_resume(self) -> list[int]:
        """Resume what qualifies, and return which campaigns were started.

        The announcement is a ``high`` event rather than a call to the
        dispatcher, so ``drain_event_alerts`` carries it exactly as it carries
        the pause. Doing both would send it twice, which is the note
        ``service.pause`` already leaves on the same decision.
        """
        from app.sending import policy
        from app.sending.scheduler import SUSTAINED_WINDOW_DAYS

        limits = policy.HealthLimits()
        resumed: list[int] = []

        with session_scope() as session:
            paused = list(
                session.execute(
                    select(Campaign).where(Campaign.state == CampaignState.PAUSED.value)
                ).scalars()
            )
            if not paused:
                return []

            # Read once for all of them: the guard is a property of the account,
            # not of any one campaign.
            hourly = recent_bounce_rate(session)
            sustained = recent_bounce_rate(session, days=SUSTAINED_WINDOW_DAYS)

            for campaign in paused:
                why = auto_resume_refusal(session, campaign, limits, hourly, sustained)
                if why:
                    # `info`, not `debug`. LOG_LEVEL is INFO, so this printed nothing
                    # at all - a campaign refused every ten minutes for five days
                    # left no trace anywhere, and the screen said only "paused".
                    log.info("auto_resume.refused", campaign_id=campaign.id, reason=why)
                    continue
                try:
                    service.resume(session, campaign, self.settings)
                except Exception as exc:
                    # `resume` re-runs the whole approval check and raises when
                    # the message, preview or selection no longer pass. That is a
                    # refusal, not a fault: it is the same gate that would stop
                    # you resuming by hand.
                    log.info(
                        "auto_resume.refused",
                        campaign_id=campaign.id,
                        reason=f"approval: {exc}",
                    )
                    continue

                record_event(
                    session,
                    "campaign.auto_resumed",
                    self._auto_resume_message(campaign, limits, sustained),
                    level="high",
                    payload={
                        "campaign_id": campaign.id,
                        "bounced": sustained[0],
                        "contacted": sustained[1],
                    },
                )
                session.flush()
                log.info("campaign.auto_resumed", campaign_id=campaign.id)
                resumed.append(campaign.id)

        return resumed

    def _auto_resume_message(
        self, campaign: Campaign, limits: Any, sustained: tuple[int, int]
    ) -> str:
        """What the alert says, including how much room it came back with.

        This used to warn that there was *almost none* - because with one
        threshold doing both jobs, a campaign resumed the instant it crossed
        back under the line it was stopped at, and one more bounce put it
        straight over again. The deadband removed that case rather than
        softening it: the least headroom the gate can now release with is three
        bounces - 3 in 100, the exact corner of both limits - so the old
        one-more-bounce warning could no longer fire at any reading it accepts.

        The margin is still worth saying, as the number it now is. An alert that
        says only "started again" makes the next pause look like thrashing.
        """
        bounced, contacted = sustained
        rate = bounced / contacted if contacted else 0.0
        lines = [
            f"Campaign #{campaign.id} '{campaign.name}' started again on its own.",
            f"Bounce rate is {rate:.2%} over the last 7 days ({bounced}/{contacted}), "
            f"back under the {limits.resume_bounce_rate:.0%} a campaign has to reach "
            f"to restart. It stops again above {limits.sustained_bounce_rate:.0%}.",
        ]
        room = _bounces_of_room(bounced, contacted, limits.sustained_bounce_rate)
        lines.append(
            f"That leaves room for {room} more "
            f"{'bounce' if room == 1 else 'bounces'} before it stops again."
        )
        lines.append("Reply 'pause' or 'stop' to this message to control it.")
        return "\n\n".join(lines)

    async def send_campaign_results(self) -> None:
        """The reply rate, once it means something.

        A summary sent the moment a campaign's queue empties reports the one
        outcome the whole system exists to produce as roughly zero, every time -
        replies arrive over the following days, which is why ``FOLLOWUP_DAYS``
        defaults to 7,21 in the first place.

        So the finish message says what went out, and this says how it did.
        """
        for outcome in await asyncio.to_thread(self._claim_campaign_results):
            await self.dispatcher.notify(
                "campaign.results", summary.results(outcome), Severity.INFO
            )

    def _claim_campaign_results(self) -> list[dict[str, Any]]:
        """Campaigns ready for a results summary, marked as reported.

        Which ones have already had one is recorded as an event rather than a
        column - the pattern ``Event.notified`` and ``last_event`` already
        establish, and it avoids a migration for a flag. There are a handful of
        campaigns; reading them all is free.
        """
        cutoff = datetime.now() - timedelta(days=RESULTS_AFTER_DAYS)
        with session_scope() as session:
            already = {
                (event.payload or {}).get("campaign_id")
                for event in session.execute(
                    select(Event).where(Event.kind == "campaign.results")
                ).scalars()
            }
            candidates = list(
                session.execute(
                    select(Campaign).where(
                        Campaign.state.in_(
                            (CampaignState.DONE.value, CampaignState.STOPPED.value)
                        ),
                        Campaign.finished_at.is_not(None),
                        Campaign.finished_at <= cutoff,
                    )
                ).scalars()
            )

            claimed = []
            for campaign in candidates:
                if campaign.id in already:
                    continue
                outcome = campaign_outcome(session, campaign.id)
                # Nothing was mailed, so there is nothing to report. A dry run
                # reaches here too, and its "results" would be all zeros.
                if not outcome["sent"] or campaign.dry_run:
                    continue
                record_event(
                    session,
                    "campaign.results",
                    f"Results reported for campaign #{campaign.id}",
                    payload={"campaign_id": campaign.id, "replied": outcome["replied"]},
                )
                claimed.append(outcome)
            return claimed

    async def maybe_send_digest(self) -> None:
        """One summary a day, in the 09:00 hour local time.

        The check used to be ``hour < 9``, so a container started at 22:00 fired
        a "daily digest" immediately.
        """
        now = datetime.now(self.settings.timezone)
        if now.hour != DIGEST_HOUR or self._last_digest == now.date():
            return
        self._last_digest = now.date()
        text = await asyncio.to_thread(self._digest_text)
        await self.dispatcher.notify("daily.digest", text)

    def _digest_text(self) -> str:
        with session_scope() as session:
            stats = send_stats(session, days=1)
            record_event(session, "daily.digest", "Daily digest generated", payload=stats)
        return (
            f"Yesterday: {stats['sent_total']} sent, {stats['bounced']} bounced, "
            f"{stats['replied']} replies ({stats['reply_rate']:.1%} reply rate)"
        )

    async def run_backup(self) -> None:
        """Nightly database dump.

        The sent-log is the one thing here that cannot be regenerated: losing it
        means re-mailing people who were already contacted.
        """
        path = await asyncio.to_thread(self.write_backup)
        if path is not None:
            log.info("backup.written", path=str(path))

    def write_backup(self) -> Path | None:
        directory = self.settings.backup_dir
        directory.mkdir(parents=True, exist_ok=True)
        stamp = date.today().isoformat()

        url = urlparse(self.settings.database_url.replace("postgresql+psycopg", "postgresql"))
        if url.scheme.startswith("sqlite"):
            source = Path(self.settings.database_url.split("///")[-1])
            if not source.exists():
                return None
            target = directory / f"sender-{stamp}.db"
            # SQLite's online backup, not a file copy: a copy taken mid-write can
            # be torn, and misses whatever is still in a write-ahead log.
            with (
                contextlib.closing(sqlite3.connect(source)) as live,
                contextlib.closing(sqlite3.connect(target)) as copy,
            ):
                live.backup(copy)
            self._prune(directory)
            return target

        target = directory / f"sender-{stamp}.sql.gz"
        if target.exists():
            # One dump per calendar day is the policy, but saying "Backup
            # written" for a file this did not touch is how you end up trusting
            # an eleven-hour-old snapshot before a risky change. Say what
            # happened.
            log.info("backup.exists", path=str(target), note="kept today's existing dump")
            return target
        if shutil.which("pg_dump") is None:
            log.warning("backup.skipped", reason="pg_dump not installed in this image")
            return None

        command = [
            "pg_dump",
            "--no-owner",
            "--no-privileges",
            f"--host={url.hostname}",
            f"--port={url.port or 5432}",
            f"--username={url.username}",
            (url.path or "/").lstrip("/"),
        ]
        result = subprocess.run(
            command,
            capture_output=True,
            env={"PGPASSWORD": url.password or "", "PATH": "/usr/bin:/bin:/usr/local/bin"},
            check=False,
        )
        if result.returncode != 0:
            log.warning("backup.failed", stderr=result.stderr.decode()[:300])
            return None
        with gzip.open(target, "wb") as handle:
            handle.write(result.stdout)
        self._prune(directory)
        return target

    def _prune(self, directory: Path) -> None:
        cutoff = datetime.now() - timedelta(days=self.settings.backup_retention_days)
        for old in directory.glob("sender-*"):
            if datetime.fromtimestamp(old.stat().st_mtime) < cutoff:
                old.unlink(missing_ok=True)


# Module-level rather than methods: both read only the session, and the
# campaign screen needs them to explain a pause without standing up a
# maintenance job and a notifier it would never use.
def auto_resume_refusal(
    session: Session,
    campaign: Campaign,
    limits: Any,
    hourly: tuple[int, int],
    sustained: tuple[int, int],
) -> str:
    """Why this campaign is not being resumed, or ``""`` to go ahead."""
    from app.sending import policy

    pause = last_pause(session, campaign.id)
    if pause is None:
        return "no recorded pause"
    payload = pause.payload or {}

    check = payload.get("check")
    if check not in (policy.CHECK_HOURLY, policy.CHECK_SUSTAINED):
        return f"pause was {check or 'unclassified'}, not a bounce guard"

    # The pause we are clearing has to be the one still in force. A hand
    # pause after an automatic one leaves the campaign paused for a reason
    # this job knows nothing about.
    if (campaign.last_error or "") != (payload.get("reason") or ""):
        return "the pause reason changed since"

    # Stricter than asking `should_auto_pause`, deliberately. That returns
    # nothing both when the rate is good and when the sample is too thin to
    # judge, and the second is not permission: a week after a pause the
    # window can read worse than the rate that caused it and still abstain,
    # because the sends that proved it have aged out. Releasing a campaign
    # because its evidence expired is the false positive this guard exists
    # to avoid.
    #
    # And against the *resume* line rather than the pause line, which is the
    # deadband: one threshold for both directions means a campaign at 5.01%
    # pauses, dilutes to 4.99%, resumes, takes one bounce and pauses again,
    # spending a delivery attempt on every lap.
    state = policy.resume_state(*sustained, limits)
    if state != policy.CLEAR:
        bounced, contacted = sustained
        if state == policy.NO_SAMPLE:
            return (
                f"only {contacted} sends in the window, under the "
                f"{limits.min_sends_for_sustained_check} needed to judge"
            )
        rate = bounced / contacted if contacted else 0.0
        return (
            f"sustained window is {rate:.1%} ({bounced}/{contacted}), above the "
            f"{limits.resume_bounce_rate:.0%} it has to come back under to restart"
        )

    # And the other two checks, from the same function the worker uses, so a
    # resume cannot disagree with the thing that would re-pause it a minute
    # later.
    verdict = policy.should_auto_pause(0, *hourly, limits, sustained=sustained)
    if verdict:
        return f"would pause again: {verdict.reason}"

    # A rolling 24 hours, not a calendar date. "Once a day" read as a date
    # allows 23:30 and 00:30 - an hour apart, and exactly the oscillation
    # this bound exists to prevent.
    last = last_event(session, "campaign.auto_resumed")
    if last is not None and datetime.now() - last < timedelta(days=1):
        return f"resumed already at {last:%Y-%m-%d %H:%M}"

    return ""


def _bounces_of_room(bounced: int, contacted: int, threshold: float) -> int:
    """How many further bounces this window absorbs before it crosses ``threshold``.

    Each new bounce is also a new send, so both ends of the fraction move:
    ``(bounced + k) / (contacted + k) > threshold``. Solving for the smallest
    such ``k`` is the whole function, and doing it in closed form rather than by
    counting upward keeps it honest about that - the denominator growing is
    exactly what makes a naive "how many until 5% of today's total" wrong.
    """
    if contacted <= 0 or threshold >= 1:
        return 0
    # Closed form, then walk up until the inequality actually holds. The
    # arithmetic is in floats and the answer is an integer, so when the boundary
    # lands exactly on one - 3 bounces in 43 at 20% solves to precisely 7 - the
    # result can come back a hair under and round the wrong way. Starting a step
    # low and confirming costs two iterations and cannot be off by one.
    start = int((threshold * contacted - bounced) / (1 - threshold)) - 1
    k = max(1, start)
    while (bounced + k) / (contacted + k) <= threshold:
        k += 1
    return k


def last_pause(session: Session, campaign_id: int) -> Event | None:
    """The most recent pause recorded for this campaign.

    Matched on the payload rather than a foreign key because that is where
    `service.pause` writes it, and there are a handful of these events.
    """
    for event in session.execute(
        select(Event).where(Event.kind == "campaign.paused").order_by(Event.id.desc())
    ).scalars():
        if (event.payload or {}).get("campaign_id") == campaign_id:
            return event
    return None
