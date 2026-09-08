"""Notification dispatch: coalescing, quiet hours, and failure tolerance.

The last of those matters most.  A notifier that raises must never be able to
interrupt a send, so the dispatcher swallows everything a backend throws.
"""

from __future__ import annotations

import asyncio
from datetime import time
from email.message import EmailMessage

import pytest

from app.notify.base import FanOutNotifier, Notification, Severity, build_notifier
from app.notify.dispatcher import NotificationDispatcher
from app.notify.email_self import EmailNotifier, _subject
from app.notify.null import NullNotifier
from app.settings import NOTIFICATION_HEADER, Settings


class ExplodingNotifier:
    name = "exploding"

    def __init__(self) -> None:
        self.attempts = 0

    def send(self, notification: Notification) -> bool:
        self.attempts += 1
        raise RuntimeError("network on fire")


class RecordingNotifier:
    def __init__(self, name: str, *, ok: bool = True) -> None:
        self.name = name
        self.ok = ok
        self.sent: list[Notification] = []

    def send(self, notification: Notification) -> bool:
        self.sent.append(notification)
        return self.ok


#: Enough of each backend's configuration to make it live.
CREDENTIALS = {
    "email": {"gmail_user": "me@gmail.com", "gmail_app_password": "x" * 16},
    "callmebot": {"whatsapp_to": "+216123", "callmebot_apikey": "key"},
    "twilio": {
        "twilio_account_sid": "sid",
        "twilio_auth_token": "token",
        "twilio_whatsapp_from": "whatsapp:+1",
    },
    "meta": {"meta_phone_number_id": "1", "meta_access_token": "t"},
}


def configured(*backends: str, **overrides: object) -> Settings:
    values: dict[str, object] = {"notify_backend": ",".join(backends) or "none"}
    for backend in backends:
        values.update(CREDENTIALS.get(backend, {}))
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


class TestBackendSelection:
    @pytest.mark.parametrize("backend", ["email", "callmebot", "twilio", "meta"])
    def test_builds_the_named_backend(self, backend: str) -> None:
        assert build_notifier(configured(backend)).name == backend

    def test_none_builds_the_null_backend(self) -> None:
        assert build_notifier(Settings(notify_backend="none")).name == "none"

    def test_rejects_an_unknown_backend(self) -> None:
        with pytest.raises(ValueError, match="unknown notify backend"):
            Settings(notify_backend="carrier-pigeon")

    def test_an_unconfigured_backend_is_dropped_not_kept_to_fail(self) -> None:
        """Left in, it would fail on every notification for the life of the
        process; dropped, it is reported once at startup."""
        assert build_notifier(Settings(notify_backend="callmebot")).name == "none"

    def test_a_dead_channel_does_not_take_a_live_one_with_it(self) -> None:
        """The whole reason for configuring two: CallMeBot's pairing can simply
        never arrive, and that must not silence notifications entirely."""
        settings = configured("email")  # callmebot named but unconfigured
        settings.notify_backend = "email,callmebot"
        assert build_notifier(settings).name == "email"


class TestBackendList:
    def test_a_single_value_still_works(self) -> None:
        assert Settings(notify_backend="callmebot").notify_backends == ("callmebot",)

    def test_several_are_parsed_in_order(self) -> None:
        assert Settings(notify_backend="email, callmebot").notify_backends == (
            "email",
            "callmebot",
        )

    def test_duplicates_collapse(self) -> None:
        assert Settings(notify_backend="email,email").notify_backends == ("email",)

    @pytest.mark.parametrize("value", ["none", "", "email,none"])
    def test_none_means_no_channels(self, value: str) -> None:
        assert Settings(notify_backend=value).notify_backends == ()

    def test_two_configured_backends_fan_out(self) -> None:
        notifier = build_notifier(configured("email", "callmebot"))
        assert notifier.name == "email+callmebot"


class TestFanOut:
    def test_every_backend_receives_the_message(self) -> None:
        a, b = RecordingNotifier("a"), RecordingNotifier("b")
        assert FanOutNotifier([a, b]).send(Notification(kind="k", text="hello")) is True
        assert [n.text for n in a.sent] == ["hello"]
        assert [n.text for n in b.sent] == ["hello"]

    def test_one_raising_does_not_stop_the_others(self) -> None:
        exploding, working = ExplodingNotifier(), RecordingNotifier("working")
        # Exploding first: the survivor must be reached *after* the failure.
        assert FanOutNotifier([exploding, working]).send(Notification(kind="k", text="x")) is True
        assert len(working.sent) == 1

    def test_delivered_if_any_backend_succeeded(self) -> None:
        failing, working = RecordingNotifier("f", ok=False), RecordingNotifier("w")
        assert FanOutNotifier([failing, working]).send(Notification(kind="k", text="x")) is True

    def test_not_delivered_when_all_fail(self) -> None:
        one, two = RecordingNotifier("a", ok=False), RecordingNotifier("b", ok=False)
        assert FanOutNotifier([one, two]).send(Notification(kind="k", text="x")) is False


class TestEmailBackend:
    def test_the_subject_carries_severity_and_the_first_line(self) -> None:
        subject = _subject(
            Notification(
                kind="reply",
                text="Reply from rh@x.tn\nsecond line",
                severity=Severity.HIGH,
            )
        )
        assert subject == "[mailer!] Reply from rh@x.tn"

    def test_a_digest_says_how_many(self) -> None:
        subject = _subject(Notification(kind="digest", text="one\ntwo\nthree"))
        assert subject == "[mailer] 3 updates"

    def test_notifications_are_marked_so_the_inbox_scan_skips_them(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Without the header our own alerts are walked by the reply scanner on
        every scan - and a bounce alert quotes the address that bounced."""
        captured: list[EmailMessage] = []

        class FakeSender:
            def __init__(self, settings: Settings) -> None: ...
            def send(self, message: EmailMessage) -> None:
                captured.append(message)

            def close(self) -> None: ...

        monkeypatch.setattr("app.notify.email_self.GmailSender", FakeSender)
        notifier = EmailNotifier(configured("email", reply_to="me@gmail.com"))
        assert notifier.send(Notification(kind="reply", text="hello")) is True
        assert captured[0][NOTIFICATION_HEADER] == "1"
        assert captured[0]["To"] == "me@gmail.com"

    def test_a_transport_failure_is_swallowed(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        class BrokenSender:
            def __init__(self, settings: Settings) -> None: ...
            def send(self, message: EmailMessage) -> None:
                raise OSError("connection reset")

            def close(self) -> None: ...

        monkeypatch.setattr("app.notify.email_self.GmailSender", BrokenSender)
        notifier = EmailNotifier(configured("email"))
        assert notifier.send(Notification(kind="k", text="x")) is False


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


class TestDeliverReportsBack:
    """`notify()` is fire-and-forget, and on a failed send `_flush` drops the
    batch. That is fine for a caller that only wants to be heard eventually, and
    wrong for one holding a durable record it is about to mark as delivered.

    The event-alert bridge does exactly that, and the failure it produced was the
    alert saying "the mailbox is unreachable" being sent over the connection that
    had just failed, then thrown away with the event already stamped notified.
    """

    async def test_a_sent_message_says_sent(self) -> None:
        notifier = NullNotifier()
        dispatcher = NotificationDispatcher(notifier, min_interval_seconds=1)
        assert await dispatcher.deliver("test", "hello", Severity.HIGH) == "sent"
        assert len(notifier.sent) == 1

    async def test_a_failed_send_says_failed(self) -> None:
        dispatcher = NotificationDispatcher(ExplodingNotifier(), min_interval_seconds=1)
        assert await dispatcher.deliver("test", "hello", Severity.HIGH) == "failed"

    async def test_quiet_hours_say_quiet_and_send_nothing(self) -> None:
        """Distinct from `failed` on purpose: the caller keeping the record
        should leave it pending, not count an attempt against it. A night of
        holding would otherwise exhaust the retries before morning."""
        notifier = NullNotifier()
        dispatcher = NotificationDispatcher(
            notifier, min_interval_seconds=1, quiet_hours=(time(0, 0), time(23, 59))
        )
        assert await dispatcher.deliver("routine", "can wait", Severity.HIGH) == "quiet"
        assert notifier.sent == []

    async def test_critical_still_ignores_quiet_hours(self) -> None:
        notifier = NullNotifier()
        dispatcher = NotificationDispatcher(
            notifier, min_interval_seconds=1, quiet_hours=(time(0, 0), time(23, 59))
        )
        assert await dispatcher.deliver("auth", "App Password rejected",
                                        Severity.CRITICAL) == "sent"
        assert len(notifier.sent) == 1

    async def test_a_raising_backend_is_a_failure_not_an_exception(self) -> None:
        """Same rule as everywhere else here: a notification problem must never
        propagate into the caller."""
        dispatcher = NotificationDispatcher(ExplodingNotifier(), min_interval_seconds=1)
        assert await dispatcher.deliver("test", "hello") == "failed"

    async def test_it_carries_a_subject_and_html(self) -> None:
        """This was the one path that could not.

        `Notification` has both fields and the email backend uses both, but the
        event-alert bridge arrived here as two strings - so a campaign that
        stopped itself went out with the first line of its body promoted to the
        subject and cut at ninety characters.
        """
        notifier = RecordingNotifier("recording")
        dispatcher = NotificationDispatcher(notifier, min_interval_seconds=1)

        outcome = await dispatcher.deliver(
            "campaign.paused", "body", Severity.HIGH,
            subject="JAGOS paused — 6.3% bounce rate over 7 days",
            html="<p>body</p>",
        )

        assert outcome == "sent"
        assert notifier.sent[0].subject == "JAGOS paused — 6.3% bounce rate over 7 days"
        assert notifier.sent[0].html == "<p>body</p>"

    async def test_a_composed_message_still_holds_for_quiet_hours(self) -> None:
        """The new arguments must not become a way around the hold. `quiet` is
        not a failure and must not spend one of the five attempts a real failure
        gets."""
        notifier = RecordingNotifier("recording")
        dispatcher = NotificationDispatcher(
            notifier, min_interval_seconds=1, quiet_hours=(time(0, 0), time(23, 59))
        )

        outcome = await dispatcher.deliver(
            "campaign.paused", "body", Severity.HIGH, subject="written", html="<p>x</p>"
        )

        assert outcome == "quiet"
        assert notifier.sent == []
