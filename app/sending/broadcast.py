"""In-process fan-out of worker activity to any connected browsers.

Deliberately lossy: each subscriber has a bounded queue and the oldest item is
dropped when it fills.  A slow browser tab must never be able to stall the send
loop, and nothing here is the system of record - the ``events`` table is.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

QUEUE_SIZE = 100

#: Ceiling on concurrent listeners. Each queue is bounded, so no single
#: subscriber can grow without limit - but the *number* of them was unbounded,
#: and a tab in a reload loop could accumulate connections until the event loop
#: suffered. One operator does not need more than a handful of open tabs.
MAX_SUBSCRIBERS = 16


class TooManySubscribers(RuntimeError):
    """The stream is at capacity.  The caller should answer 503."""


class Broadcaster:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def publish(self, payload: dict[str, Any]) -> None:
        for queue in list(self._subscribers):
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(payload)

    @contextlib.asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[dict[str, Any]]]:
        if len(self._subscribers) >= MAX_SUBSCRIBERS:
            raise TooManySubscribers(
                f"{MAX_SUBSCRIBERS} live-activity streams are already open"
            )
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=QUEUE_SIZE)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    def subscriber_count(self) -> int:
        return len(self._subscribers)


broadcaster = Broadcaster()
