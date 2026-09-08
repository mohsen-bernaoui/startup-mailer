"""Rate limiting, coalescing and quiet hours.

Three rules, all of them about keeping the phone usable:

* at most one message every ``NOTIFY_MIN_INTERVAL_SECONDS`` (CallMeBot itself
  allows roughly one a minute, so this is a real constraint, not politeness);
* anything queued during that interval is merged into the next message rather
  than dropped or spammed one by one;
* during quiet hours only ``CRITICAL`` gets through - everything else waits for
  morning.

The whole thing is failure-tolerant on purpose.  ``notify()`` never raises, so
no path through the send loop can be broken by a notification problem.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, time

from app.logging import get_logger
from app.notify.base import Notification, Notifier, Severity

log = get_logger(__name__)

#: Beyond this, the merged message is truncated - WhatsApp is not a log viewer.
MAX_COALESCED = 8


def in_quiet_hours(now: time, start: time, end: time) -> bool:
    """Quiet hours normally wrap midnight (22:00-08:00), so the comparison
    flips depending on whether the window crosses the day boundary."""
    if start <= end:
        return start <= now < end
    return now >= start or now < end


class NotificationDispatcher:
    def __init__(
        self,
        notifier: Notifier,
        *,
        min_interval_seconds: int = 60,
        quiet_hours: tuple[time, time] | None = None,
    ) -> None:
        self._notifier = notifier
        self._min_interval = min_interval_seconds
        self._quiet_hours = quiet_hours
        self._pending: list[Notification] = []
        self._held: list[Notification] = []
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._stopping = False

    @property
    def backend_name(self) -> str:
        return getattr(self._notifier, "name", "unknown")

    async def start(self) -> None:
        if self._task is None:
            self._stopping = False
            self._task = asyncio.create_task(self._run(), name="notification-dispatcher")

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def notify(
        self, kind: str, text: str, severity: Severity = Severity.INFO
    ) -> None:
        """Queue a notification.  Never raises."""
        try:
            async with self._lock:
                self._pending.append(Notification(kind=kind, text=text, severity=severity))
            self._wake.set()
        except Exception as exc:
            log.warning("notify.queue_failed", kind=kind, error=str(exc))

    async def deliver(
        self,
        kind: str,
        text: str,
        severity: Severity = Severity.INFO,
        *,
        subject: str = "",
        html: str = "",
    ) -> str:
        """Send now and say what happened: ``sent``, ``quiet`` or ``failed``.

        ``notify()`` with an answer.  The queue is fire-and-forget - it coalesces,
        it holds, and on a failed send it drops the batch - which is fine for a
        caller that only wants to be heard eventually, and wrong for one holding
        a durable record it is about to mark as delivered.  The event alerts do
        exactly that, and the failure mode was the alert saying "the mailbox is
        unreachable" being sent over the connection that had just failed, then
        thrown away.

        Quiet hours are honoured rather than bypassed, which is the whole
        difference from :meth:`send_now`: ``quiet`` is not a failure, and a
        caller keeping its own record should leave it pending rather than count
        an attempt against it.  Held that way, the record outlives a restart -
        the in-memory ``_held`` list does not.

        ``subject`` and ``html`` exist because this was the one path that could
        not carry them.  Every mail-command reply goes out composed, but an alert
        raised from the events table arrived here as two strings, so the email
        backend fell back to promoting the first line of the body as the subject
        and truncating it at ninety characters.  The most important message this
        application sends - a campaign that stopped itself - was the one that
        arrived cut mid-sentence with no HTML part.

        Not :meth:`send_rendered`, which takes a whole composed message but
        returns a bool and ignores quiet hours: the caller here keeps a durable
        record and needs the three-way answer to know whether the alert is still
        owed.
        """
        if self._quiet_now() and severity is not Severity.CRITICAL:
            return "quiet"
        notification = Notification(
            kind=kind, text=text, severity=severity, subject=subject, html=html
        )
        sent = await asyncio.to_thread(self._safe_send, notification)
        return "sent" if sent else "failed"

    def _quiet_now(self) -> bool:
        return self._quiet_hours is not None and in_quiet_hours(
            datetime.now().time(), *self._quiet_hours
        )

    async def send_rendered(self, notification: Notification) -> bool:
        """Send an already-composed notification, subject, HTML and all.

        The queue takes a kind and a string because that is all most callers
        have. A rendered message carries its own subject, its HTML part and -
        for an answer to a mail command - the headers that put it back in the
        conversation you asked from, none of which survive being flattened into
        two arguments.

        Never queued: coalescing several of these would merge threads that must
        stay apart, and an answer you asked for thirty seconds ago is not
        something to hold until the next flush.
        """
        return await asyncio.to_thread(self._safe_send, notification)

    async def send_now(
        self,
        kind: str,
        text: str,
        severity: Severity = Severity.INFO,
        message_id: str = "",
        subject: str = "",
        html: str = "",
    ) -> bool:
        """Bypass the queue - used by the "send a test message" button, where
        the whole point is immediate feedback.

        Also the only way to send a notification that can be replied to: the
        queue coalesces, and a digest has one Message-ID and several subjects,
        so a reply to it could not say which campaign it meant.
        """
        notification = Notification(
            kind=kind, text=text, severity=severity, message_id=message_id,
            subject=subject, html=html,
        )
        return await asyncio.to_thread(self._safe_send, notification)

    # --- internals ---------------------------------------------------------

    async def _run(self) -> None:
        while not self._stopping:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self._min_interval)
            self._wake.clear()
            if not self._stopping:
                await self._flush()
                await asyncio.sleep(self._min_interval)

    async def _flush(self) -> None:
        async with self._lock:
            batch, self._pending = self._pending, []

        quiet = self._quiet_now()
        if quiet:
            self._held.extend(n for n in batch if not n.urgent)
            batch = [n for n in batch if n.urgent]
        elif self._held:
            # Quiet hours are over: whatever waited overnight goes out now,
            # ahead of anything queued since.  Without this the held list would
            # only ever drain on an explicit call, which nothing makes.
            batch = [*self._held, *batch]
            self._held.clear()

        if not batch:
            return

        notification = self._coalesce(batch)
        await asyncio.to_thread(self._safe_send, notification)

    @staticmethod
    def _coalesce(batch: list[Notification]) -> Notification:
        if len(batch) == 1:
            return batch[0]
        severity = max((n.severity for n in batch), key=_severity_rank)
        lines = [n.text for n in batch[:MAX_COALESCED]]
        if len(batch) > MAX_COALESCED:
            lines.append(f"... and {len(batch) - MAX_COALESCED} more")
        return Notification(kind="digest", text="\n".join(lines), severity=severity)

    def _safe_send(self, notification: Notification) -> bool:
        try:
            return self._notifier.send(notification)
        except Exception as exc:
            log.warning(
                "notify.backend_raised",
                backend=self.backend_name,
                kind=notification.kind,
                error=str(exc),
            )
            return False


def _severity_rank(severity: Severity) -> int:
    return {Severity.INFO: 0, Severity.HIGH: 1, Severity.CRITICAL: 2}[severity]
