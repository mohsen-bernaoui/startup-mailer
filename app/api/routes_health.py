"""Health, readiness and the notification test button."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.api.deps import SessionDep, SettingsDep, runtime
from app.db.models import CampaignSchedule
from app.db.repositories import undelivered_alerts
from app.notify import Severity
from app.sending.scheduler import MAX_IDLE_SLEEP_SECONDS
from app.sending.smtp_client import GmailSender
from app.settings import Settings

router = APIRouter(tags=["health"])

#: Floor for "the worker is wedged".  The real threshold is derived from the
#: active schedule, because a legitimate batch pause is silence by design and a
#: fixed 300s would have declared every normal pause a failure.
MIN_STALE_TICK_SECONDS = 300

#: Head-room over the longest legitimate pause before calling the worker dead.
STALE_TICK_MARGIN = 2.0


def _stale_after(session: Session, settings: Settings) -> int:
    """How long the worker may legitimately stay quiet.

    A campaign pausing 15 minutes between batches, or idling overnight outside
    its send window, is not a fault.  Only silence well beyond the longest
    scheduled pause means something is stuck.

    ``MAX_IDLE_SLEEP_SECONDS`` is in here because the batch pause is *not* the
    longest legitimate wait, and reading it as though it were had a daily cost:
    when the day's allowance is spent the worker sleeps for up to an hour, this
    returned thirty minutes, and Docker restarted a perfectly healthy container
    every afternoon and every night. The limit is now derived from the worker's
    own maximum sleep rather than guessed alongside it.
    """
    longest = session.execute(select(func.max(CampaignSchedule.batch_pause_minutes))).scalar()
    pause_seconds = (longest or settings.default_batch_pause_minutes) * 60
    quiet = max(pause_seconds, MAX_IDLE_SLEEP_SECONDS)
    return max(MIN_STALE_TICK_SECONDS, int(quiet * STALE_TICK_MARGIN))


@router.get("/health")
def health(session: SessionDep, settings: SettingsDep) -> dict[str, Any]:
    """What Docker's healthcheck polls, and what the dashboard shows.

    Reports liveness rather than just "the process is up": a container that is
    running but whose worker died is not healthy.
    """
    try:
        session.execute(text("SELECT 1"))
        database_ok = True
        database_error = ""
    except Exception as exc:
        database_ok = False
        database_error = str(exc)

    worker = runtime.worker
    last_tick = worker.last_tick if worker else None
    tick_age = (datetime.now() - last_tick).total_seconds() if last_tick else None
    stale_after = _stale_after(session, settings)
    ticking = tick_age is None or tick_age < stale_after
    worker_ok = bool(worker and worker.running and ticking)

    problems = settings.check_ready_to_send()
    warnings = settings.check_warnings()

    return {
        "status": "ok" if database_ok and worker_ok else "degraded",
        "database": {"ok": database_ok, "error": database_error},
        "worker": {
            "running": bool(worker and worker.running),
            "last_tick": last_tick.isoformat() if last_tick else None,
            "seconds_since_tick": round(tick_age) if tick_age is not None else None,
            "stale_after_seconds": stale_after,
            "last_error": worker.last_error if worker else "",
        },
        "notifications": {
            "backend": settings.notify_backend,
            "backends": list(settings.notify_backends),
            "active": runtime.dispatcher.backend_name if runtime.dispatcher else "none",
            "dispatcher_running": runtime.dispatcher is not None,
            # Alerts that were raised, retried, and never got through. The
            # failure is otherwise invisible: the event sits in the feed and
            # simply never reached your phone, which looks exactly like an alert
            # nobody ever raised.
            "undelivered": undelivered_alerts(session),
        },
        # Warnings are reported apart from problems and never affect ``ready``:
        # an unconfigured notification channel is worth seeing and must not stop
        # a campaign that would send perfectly well without it.
        "send_readiness": {"ready": not problems, "problems": problems, "warnings": warnings},
        "timezone": settings.tz,
    }


@router.get("/health/live")
def liveness(session: SessionDep, settings: SettingsDep) -> JSONResponse:
    """What Docker restarts on, as opposed to what the dashboard displays.

    ``/api/health`` always returned 200, including when it said "degraded", so
    ``curl -fsS`` could never fail and a dead worker was never restarted. This
    endpoint fails only for the two conditions a restart actually repairs, and
    tolerates the long legitimate silences of a paced campaign.
    """
    failures: list[str] = []
    # Reported, never raised: a health endpoint that 500s tells the probe less
    # than one that explains itself.
    try:
        session.execute(text("SELECT 1"))
    except Exception as exc:
        failures.append(f"database unreachable: {exc}")

    worker = runtime.worker
    if worker is None or not worker.running:
        failures.append("send worker is not running")
    elif worker.last_tick is not None:
        age = (datetime.now() - worker.last_tick).total_seconds()
        limit = _stale_after(session, settings)
        if age > limit:
            failures.append(f"worker has not ticked for {round(age)}s (limit {limit}s)")

    body = {"alive": not failures, "failures": failures}
    return JSONResponse(body, status_code=200 if not failures else 503)


@router.post("/notify/test")
async def notify_test(settings: SettingsDep) -> dict[str, Any]:
    """Prove notifications work before a campaign depends on them."""
    dispatcher = runtime.dispatcher
    if dispatcher is None:
        raise HTTPException(status_code=503, detail="notification dispatcher is not running")
    delivered = await dispatcher.send_now(
        "test",
        f"Test message from the mailer at {datetime.now():%H:%M}. "
        "If you can read this, alerts are working.",
        Severity.HIGH,
    )
    # Which channels are live, and why any named one is not.  Without this the
    # button could only say "delivered" or not, which with several channels
    # configured says nothing about which of them worked.
    configured = list(settings.notify_backends)
    skipped = {name: settings.notifier_problems(name) for name in configured}
    skipped = {name: why for name, why in skipped.items() if why}

    if delivered:
        hint = ""
    elif not configured:
        hint = (
            "NOTIFY_BACKEND is 'none' - set it to 'email' to use the Gmail "
            "account already configured."
        )
    elif skipped:
        hint = " ".join(skipped.values())
    else:
        hint = (
            "Every configured channel refused the message. Check the log for "
            "'notify.backend_failed' - it names the one that failed and why."
        )

    return {
        "delivered": delivered,
        "backend": dispatcher.backend_name,
        "configured": configured,
        "unconfigured": skipped,
        "hint": hint,
    }


@router.post("/smtp/verify")
def smtp_verify(settings: SettingsDep) -> dict[str, Any]:
    """Log in to Gmail and disconnect, so a bad App Password is found now."""
    ok, message = GmailSender(settings).verify_credentials()
    return {"ok": ok, "detail": message}
