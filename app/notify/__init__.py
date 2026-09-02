"""WhatsApp notifications.

One :class:`~app.notify.base.Notifier` protocol, several backends, and a
dispatcher that rate-limits, coalesces and respects quiet hours so a busy
campaign does not turn into a phone full of pings.
"""

from app.notify.base import (
    FanOutNotifier,
    Notification,
    Notifier,
    Severity,
    build_notifier,
)
from app.notify.dispatcher import NotificationDispatcher

__all__ = [
    "FanOutNotifier",
    "Notification",
    "NotificationDispatcher",
    "Notifier",
    "Severity",
    "build_notifier",
]
