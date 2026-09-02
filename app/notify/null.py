"""No-op backend: used by tests, dry runs, and ``NOTIFY_BACKEND=none``.

Records what it was asked to send so tests can assert on notifications without
touching the network.
"""

from __future__ import annotations

from app.logging import get_logger
from app.notify.base import Notification

log = get_logger(__name__)


class NullNotifier:
    name = "none"

    def __init__(self) -> None:
        self.sent: list[Notification] = []

    def send(self, notification: Notification) -> bool:
        self.sent.append(notification)
        log.info(
            "notification.suppressed",
            kind=notification.kind,
            severity=notification.severity.value,
            text=notification.text,
        )
        return True
