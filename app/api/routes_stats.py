"""Statistics, the activity feed, the suppression list, and the kill switch."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel

from app.api.deps import SessionDep, SettingsDep, runtime
from app.campaigns import service
from app.db.repositories import (
    campaign_progress,
    recent_events,
    running_campaign,
    send_stats,
    sending_days_before,
    sends_today,
)
from app.sending import policy

router = APIRouter(tags=["stats"])


@router.get("/stats")
def stats(session: SessionDep, days: int = 30) -> dict[str, Any]:
    return send_stats(session, days=days)


@router.get("/events")
def events(session: SessionDep, limit: int = 50) -> dict[str, Any]:
    return {
        "events": [
            {
                "id": event.id,
                "ts": event.ts.isoformat() if event.ts else None,
                "level": event.level,
                "kind": event.kind,
                "message": event.message,
            }
            for event in recent_events(session, limit=limit)
        ]
    }


@router.get("/dashboard")
def dashboard(session: SessionDep, settings: SettingsDep) -> dict[str, Any]:
    """One call for the front page: what is running, today's budget, recent news."""
    now = datetime.now(settings.timezone)
    campaign = running_campaign(session)
    sent_today = sends_today(session, now.date())
    day_index = policy.sending_day_index(sending_days_before(session, now.date()))

    quota = campaign.schedule.daily_quota if campaign and campaign.schedule else (
        settings.default_daily_quota
    )
    allowance = policy.daily_allowance(
        campaign_quota=quota,
        settings_cap=settings.daily_cap,
        sent_today=sent_today,
        sending_day_index=day_index,
        warmup_enabled=settings.warmup_enabled,
    )

    window_open = (
        policy.in_send_window(
            now,
            campaign.schedule.window_start if campaign and campaign.schedule
            else settings.default_send_window.split("-")[0],
            campaign.schedule.window_end if campaign and campaign.schedule
            else settings.default_send_window.split("-")[1],
            campaign.schedule.weekdays if campaign and campaign.schedule
            else settings.default_weekdays,
        )
    )

    return {
        "now": now.isoformat(timespec="seconds"),
        "timezone": settings.tz,
        "active_campaign": None
        if campaign is None
        else {
            "id": campaign.id,
            "name": campaign.name,
            "state": campaign.state,
            "dry_run": campaign.dry_run,
            "progress": campaign_progress(session, campaign.id),
        },
        "today": {
            "sent": sent_today,
            "allowed": allowance.allowed,
            "reason": allowance.reason,
            "warmup_day": day_index if settings.warmup_enabled else None,
        },
        "window": {"open": window_open.allowed, "reason": window_open.reason},
        "worker": {
            "running": bool(runtime.worker and runtime.worker.running),
            "last_error": runtime.worker.last_error if runtime.worker else "",
        },
        "events": [
            {"ts": e.ts.isoformat() if e.ts else None, "level": e.level, "message": e.message}
            for e in recent_events(session, limit=15)
        ],
    }


class KillBody(BaseModel):
    reason: str = "manual kill switch"


@router.post("/kill")
def kill(session: SessionDep, payload: KillBody) -> dict[str, Any]:
    """Stop every campaign immediately.

    Deliberately blunt and always available: when something is going wrong, the
    thing you want is one button that halts everything, not a per-campaign hunt.
    """
    stopped = service.kill_all(session, payload.reason)
    if runtime.worker is not None:
        runtime.worker.wake()
    return {"stopped": stopped, "reason": payload.reason}


@router.get("/suppression")
def get_suppression(settings: SettingsDep) -> dict[str, Any]:
    path = settings.suppression_file
    return {
        "path": str(path),
        "content": path.read_text(encoding="utf-8") if path.exists() else "",
    }


class SuppressionBody(BaseModel):
    content: str


@router.put("/suppression")
def put_suppression(settings: SettingsDep, payload: SuppressionBody) -> dict[str, Any]:
    """Replace the suppression list.

    Picked up without a restart - the worker re-reads the file whenever its
    modification time changes.
    """
    path = settings.suppression_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload.content, encoding="utf-8")
    if runtime.worker is not None:
        runtime.worker.suppression.reload()
    entries = [
        line
        for line in payload.content.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    return {"path": str(path), "entries": len(entries)}
