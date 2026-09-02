"""Notification dispatch: coalescing, quiet hours, and failure tolerance.

The last of those matters most.  A notifier that raises must never be able to
interrupt a send, so the dispatcher swallows everything a backend throws.
"""

from __future__ import annotations

import asyncio
from datetime import time

import pytest

from app.notify.base import Notification, Severity, build_notifier
from app.notify.dispatcher import NotificationDispatcher
from app.notify.null import NullNotifier
from app.settings import Settings


class ExplodingNotifier:
    name = "exploding"

    def __init__(self) -> None:
        self.attempts = 0

    def send(self, notification: Notification) -> bool:
        self.attempts += 1
        raise RuntimeError("network on fire")


class TestBackendSelection:
    @pytest.mark.parametrize(
        ("backend", "expected"),
        [("none", "none"), ("callmebot", "callmebot"), ("twilio", "twilio"), ("meta", "meta")],
    )
    def test_builds_the_named_backend(self, backend: str, expected: str) -> None:
        notifier = build_notifier(Settings(notify_backend=backend))
        assert notifier.name == expected

    def test_rejects_an_unknown_backend(self) -> None:
        with pytest.raises(ValueError, match="notify_backend must be one of"):
            Settings(notify_backend="carrier-pigeon")


class TestDispatcher:
    async def test_a_raising_backend_never_escapes(self) -> None:
        notifier = ExplodingNotifier()
        dispatcher = NotificationDispatcher(notifier, min_interval_seconds=1)
        # Both paths must swallow it: the direct one and the queued one.
        assert await dispatcher.send_now("test", "hello") is False
        await dispatcher.notify("test", "hello")
        await dispatcher._flush()
        assert notifier.attempts == 2

    async def test_several_events_coalesce_into_one_message(self) -> None:
        notifier = NullNotifier()
        dispatcher = NotificationDispatcher(notifier, min_interval_seconds=1)
        for index in range(3):
            await dispatcher.notify("test", f"event {index}")
        await dispatcher._flush()
        assert len(notifier.sent) == 1
        assert notifier.sent[0].kind == "digest"
        assert "event 0" in notifier.sent[0].text
        assert "event 2" in notifier.sent[0].text

    async def test_a_single_event_is_not_wrapped_in_a_digest(self) -> None:
        notifier = NullNotifier()
        dispatcher = NotificationDispatcher(notifier, min_interval_seconds=1)
        await dispatcher.notify("solo", "just one")
        await dispatcher._flush()
        assert notifier.sent[0].kind == "solo"

    async def test_quiet_hours_hold_routine_alerts(self) -> None:
        notifier = NullNotifier()
        # A window covering the whole day, so "now" is always inside it.
        dispatcher = NotificationDispatcher(
            notifier, min_interval_seconds=1, quiet_hours=(time(0, 0), time(23, 59))
        )
        await dispatcher.notify("routine", "can wait", Severity.INFO)
        await dispatcher._flush()
        assert notifier.sent == []

        # Quiet hours end; the next flush drains what waited, with no explicit
        # release call - nothing in production would make one.
        dispatcher._quiet_hours = None
        await dispatcher._flush()
        assert len(notifier.sent) == 1
        assert "can wait" in notifier.sent[0].text

    async def test_critical_alerts_ignore_quiet_hours(self) -> None:
        notifier = NullNotifier()
        dispatcher = NotificationDispatcher(
            notifier, min_interval_seconds=1, quiet_hours=(time(0, 0), time(23, 59))
        )
        await dispatcher.notify("auth", "App Password rejected", Severity.CRITICAL)
        await dispatcher._flush()
        assert len(notifier.sent) == 1
        assert notifier.sent[0].severity is Severity.CRITICAL

    async def test_a_coalesced_batch_takes_the_highest_severity(self) -> None:
        notifier = NullNotifier()
        dispatcher = NotificationDispatcher(notifier, min_interval_seconds=1)
        await dispatcher.notify("a", "routine", Severity.INFO)
        await dispatcher.notify("b", "a reply arrived", Severity.HIGH)
        await dispatcher._flush()
        assert notifier.sent[0].severity is Severity.HIGH

    async def test_start_and_stop_are_clean(self) -> None:
        dispatcher = NotificationDispatcher(NullNotifier(), min_interval_seconds=1)
        await dispatcher.start()
        await asyncio.sleep(0)
        await dispatcher.stop()
