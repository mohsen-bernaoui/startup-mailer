"""What is about to be sent, why it is or is not moving, and skipping one.

The send order has always been deterministic and has never been visible outside
a per-campaign button that rendered a static list of positions. This is the
answer to the question that button could not answer: *what goes out next, when,
and if nothing is going out right now, why not.*
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app.api.deps import SessionDep, SettingsDep, runtime
from app.campaigns import upcoming as up
from app.db.models import QueueEntry, QueueState
from app.db.repositories import record_event

router = APIRouter(prefix="/queue", tags=["queue"])


@router.get("/upcoming")
def list_upcoming(
    session: SessionDep,
    settings: SettingsDep,
    limit: int = Query(default=25, ge=1, le=up.MAX_PROJECTED),
) -> dict[str, Any]:
    """The next messages in send order, with a projected time for each.

    Follow-ups are included and come first, because that is the order the worker
    takes them - a list of campaign rows alone would be wrong at the head.
    """
    # The worker is passed so the projection starts from its real batch
    # position rather than from zero, which is what made it predict a send
    # ninety seconds away during a fifteen-minute batch pause.
    plan = up.upcoming(session, settings, limit=limit, worker=runtime.worker)
    state = up.why_not_sending(session, settings, worker=runtime.worker)
    campaign = up.active_campaign(session)

    return {
        "sending": state["sending"],
        "reason": state["reason"],
        "resumes_at": state["resumes_at"],
        # `blocking` separates "waiting for the window" from "cannot send at
        # all". Both stop mail going out; only one of them needs you.
        "blocking": state["blocking"],
        "campaign": None
        if campaign is None
        else {"id": campaign.id, "name": campaign.name, "state": campaign.state},
        "pending_total": plan.pending_total,
        "followups_due": plan.followups_due,
        "finishes_at": plan.finishes_at.isoformat(timespec="seconds")
        if plan.finishes_at
        else None,
        # The server's own clock, so the browser can count down against the same
        # time the projections were computed from rather than its own.
        "now": datetime.now(settings.timezone).isoformat(timespec="seconds"),
        "timezone": settings.tz,
        "items": [item.as_dict() for item in plan.items],
    }


class SkipBody(BaseModel):
    reason: str = ""


@router.post("/{entry_id}/skip")
def skip(session: SessionDep, entry_id: int, payload: SkipBody) -> dict[str, Any]:
    """Take one address out of this campaign's queue without blacklisting it.

    Being able to see what is coming creates the need to change your mind about
    one of them. The only previous way to stop a single queued address was to
    blacklist it, which is permanent and global - far too heavy for "I already
    applied there last month".
    """
    entry = session.get(QueueEntry, entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="queue entry not found")
    if entry.state != QueueState.PENDING.value:
        raise HTTPException(
            status_code=409,
            detail=f"that entry is already {entry.state} - only a pending one can be skipped",
        )

    entry.state = QueueState.SKIPPED.value
    entry.note = (payload.reason or "skipped by hand")[:255]
    record_event(
        session,
        "queue.skipped",
        f"Skipped queue entry {entry_id}: {entry.note}",
        payload={"entry_id": entry_id, "campaign_id": entry.campaign_id},
    )
    session.flush()
    return {"entry_id": entry_id, "state": entry.state, "note": entry.note}


__all__ = ["router"]
