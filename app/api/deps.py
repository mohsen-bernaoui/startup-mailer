"""Shared dependencies and the process-wide runtime handle.

The worker, the maintenance loop and the notification dispatcher are created
once in the application lifespan and reached from routes through
:data:`runtime` rather than module globals scattered around.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.db.engine import get_session
from app.maintenance import Maintenance
from app.notify import NotificationDispatcher
from app.sending.scheduler import Worker
from app.settings import Settings, get_settings


@dataclass
class Runtime:
    """Long-lived objects owned by the application lifespan."""

    worker: Worker | None = None
    maintenance: Maintenance | None = None
    dispatcher: NotificationDispatcher | None = None

    def require_worker(self) -> Worker:
        if self.worker is None:
            raise RuntimeError("worker is not running")
        return self.worker

    def require_dispatcher(self) -> NotificationDispatcher:
        if self.dispatcher is None:
            raise RuntimeError("notification dispatcher is not running")
        return self.dispatcher


runtime = Runtime()


def db_session() -> Iterator[Session]:
    session = get_session()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


SessionDep = Annotated[Session, Depends(db_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
