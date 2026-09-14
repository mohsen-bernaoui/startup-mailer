"""Statistics, the activity feed, the suppression list, and the kill switch."""

from __future__ import annotations

import csv
import io
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Response
from pydantic import BaseModel
from sqlalchemy import select

from app import blocklist
from app.api.deps import SessionDep, SettingsDep, runtime
from app.campaigns import service
from app.campaigns.schedule import WARMUP_LADDER, warmup_quota
from app.db.models import Campaign, Recipient, Send, Template
from app.db.repositories import (
    DEBUG,
    bounce_forecast,
    campaign_progress,
    daily_activity,
    followup_counts,
    followup_sends_today,
    last_event,
    overall_progress,
    queued_campaigns,
    recent_bounce_rate,
    recent_events,
    recent_replies,
    recipients_by_status,
    running_campaign,
    send_stats,
    sending_days_before,
    sends_today,
    status_breakdown,
    undelivered_alerts,
    variant_performance,
)
from app.sending import policy
from app.sending.policy import HealthLimits
from app.sending.scheduler import SUSTAINED_WINDOW_DAYS

router = APIRouter(tags=["stats"])


def _rate(part: int, whole: int) -> float:
    return round(part / whole, 4) if whole else 0.0


@router.get("/stats")
def stats(
    session: SessionDep,
    settings: SettingsDep,
    days: int | None = 30,
    campaign_id: int | None = None,
    step: int | None = None,
) -> dict[str, Any]:
    """Sending outcomes, narrowed the same way in every number returned.

    Three filters, each answering a question nothing else on the screen answers:
    which campaign, over what period, and initial messages against follow-ups.
    ``days=0`` or omitted-as-null means all time; ``step=-1`` means any
    follow-up, since with ``FOLLOWUP_DAYS=7,21`` that is steps 1 and 2 rather
    than a single number.

    The payload carries the two chart series as well. The Stats screen used to
    fetch those from ``/dashboard``, which knows nothing about any filter, so
    narrowing the tables left the charts above them showing everything.
    """
    limits = HealthLimits()
    return {
        **send_stats(session, days=days or None, campaign_id=campaign_id, step=step),
        # The rate that pauses every campaign, and the sample it needs before it
        # will act. A deliverability chart without them draws a percentage
        # against nothing; the threshold is the only reason the number matters,
        # and it lived in a dataclass no screen could reach.
        # Three numbers, three jobs, and the chart needs to know which one it is
        # drawing against. It plots a *daily* rate and used to label the line
        # "pauses at 20%" - but 20% is the *hourly* limit, so a day averaging 4%
        # could contain an hour at 30% that stopped everything and the chart
        # showed neither.
        "bounce_threshold": limits.max_bounce_rate,
        "bounce_check_minimum": limits.min_sends_for_bounce_check,
        "sustained_threshold": limits.sustained_bounce_rate,
        "sustained_minimum": limits.min_sends_for_sustained_check,
        "warn_threshold": limits.warn_bounce_rate,
        # When the guard stops blocking, and what it reads until then.
        # Deliberately outside the `send_stats` spread above, because it is the
        # one thing on this screen the three filters must *not* narrow: the guard
        # reads the whole account, and a forecast filtered to one campaign would
        # describe a rule that does not exist.
        "forecast": bounce_forecast(session, limits),
        "auto_resume": settings.auto_resume_enabled,
    }


@router.get("/defaults")
def defaults(settings: SettingsDep) -> dict[str, Any]:
    """Configured pacing defaults, so the schedule form proposes what ``.env``
    actually says rather than values hardcoded in the HTML."""
    start, end = settings.default_send_window.split("-")
    return {
        "daily_quota": settings.default_daily_quota,
        "window_start": start.strip(),
        "window_end": end.strip(),
        "weekdays": settings.default_weekdays,
        "delay_seconds": settings.default_delay_seconds,
        "batch_size": settings.default_batch_size,
        "batch_pause_minutes": settings.default_batch_pause_minutes,
        "per_domain_cap": settings.max_per_domain_per_campaign,
        "daily_cap": settings.daily_cap,
        "confirm_threshold": settings.confirm_threshold,
        "timezone": settings.tz,
    }


@router.get("/export.csv")
def export_csv(session: SessionDep) -> Response:
    """Everything contacted, as CSV, for tracking applications elsewhere.

    Carries the step, template and variant so it can answer "which pitch did
    this company get, and did they reply?" - which the CLI export could not.
    """
    rows = session.execute(
        select(
            # First column, because it is the one that still means something in
            # a spreadsheet six months from now: `Recipient.id` is a sequence
            # number that a re-extraction reassigns, and this is derived from the
            # address itself.
            Recipient.public_id,
            Recipient.email,
            Recipient.domain,
            Recipient.status,
            Send.step,
            Send.status,
            Send.bounce_reason,
            Send.sent_at,
            Template.name,
            Template.variant,
            Campaign.name,
        )
        .join(Send, Send.recipient_id == Recipient.id)
        .join(Template, Send.template_id == Template.id, isouter=True)
        .join(Campaign, Send.campaign_id == Campaign.id, isouter=True)
        .order_by(Send.sent_at)
    ).all()

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        ["id", "email", "domain", "outcome", "step", "send_status", "bounce_reason",
         "sent_at", "template", "variant", "campaign"]
    )
    for row in rows:
        writer.writerow(["" if value is None else value for value in row])

    stamp = datetime.now().strftime("%Y%m%d")
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="applications-{stamp}.csv"'},
    )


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
    """Everything the front page needs, in one call.

    Built around outcomes rather than machinery: replies first, then list
    health, then how far through you are, then what the worker is doing and
    about to do.  The previous version never mentioned replies at all.
    """
    now = datetime.now(settings.timezone)
    campaign = running_campaign(session)
    schedule = campaign.schedule if campaign else None
    sent_today = sends_today(session, now.date())
    day_index = policy.sending_day_index(sending_days_before(session, now.date()))

    quota = schedule.daily_quota if schedule else settings.default_daily_quota
    ceiling = min(quota, settings.daily_cap)
    if settings.warmup_enabled:
        ceiling = warmup_quota(day_index, ceiling)
    allowance = policy.daily_allowance(
        campaign_quota=quota,
        settings_cap=settings.daily_cap,
        sent_today=sent_today,
        sending_day_index=day_index,
        warmup_enabled=settings.warmup_enabled,
    )

    window_start = schedule.window_start if schedule else settings.default_send_window.split("-")[0]
    window_end = schedule.window_end if schedule else settings.default_send_window.split("-")[1]
    weekdays = schedule.weekdays if schedule else settings.default_weekdays
    window_open = policy.in_send_window(now, window_start, window_end, weekdays)

    # Grouped once and shared: overall_progress and status_breakdown are two
    # views of the same counts and each used to run the query itself.
    by_status = recipients_by_status(session)
    progress = overall_progress(session, by_status)
    worker = runtime.worker
    problems = settings.check_ready_to_send()
    warnings = settings.check_warnings()

    return {
        "now": now.isoformat(timespec="seconds"),
        "timezone": settings.tz,
        # --- outcomes -------------------------------------------------------
        # Both rates are measured against people contacted, not against send
        # rows, so the headline number and its percentage always describe the
        # same thing.  Mixing the two made a dashboard that showed "2 bounced,
        # 0.0% bounce rate".
        "replies": {
            "total": progress["replied"],
            "rate": _rate(progress["replied"], progress["contacted"]),
            "recent": recent_replies(session, limit=6),
        },
        "bounces": {
            "total": progress["bounced"],
            "rate": _rate(progress["bounced"], progress["contacted"]),
            # Lifetime hides the trend that matters. This list's rate more than
            # halved across four days as the MX sweep landed, and the headline
            # still read the average of the bad start. The rolling figure is also
            # the one the guard reads, so the screen and the thing that stops the
            # campaign are finally looking at the same number.
            "recent_rate": _rate(
                *recent_bounce_rate(session, days=SUSTAINED_WINDOW_DAYS)
            ),
            "recent_days": SUSTAINED_WINDOW_DAYS,
            "pauses_at": HealthLimits().sustained_bounce_rate,
        },
        "progress": {
            **progress,
            "percent": round(progress["contacted"] / progress["total"] * 100, 1)
            if progress["total"]
            else 0.0,
            "days_left_at_current_pace": (
                -(-progress["remaining"] // ceiling) if ceiling else None
            ),
        },
        # --- right now ------------------------------------------------------
        "today": {
            "sent": sent_today,
            "ceiling": ceiling,
            "allowed": allowance.allowed,
            "reason": allowance.reason,
            "warmup_day": day_index if settings.warmup_enabled else None,
            "warmup_rungs": len(WARMUP_LADDER),
        },
        "window": {
            "open": window_open.allowed,
            "reason": window_open.reason,
            "start": window_start,
            "end": window_end,
            "weekdays": weekdays,
        },
        "next_send_at": (
            worker.next_send_at.isoformat(timespec="seconds")
            if worker and worker.next_send_at
            else None
        ),
        # --- campaigns ------------------------------------------------------
        "active_campaign": None
        if campaign is None
        else {
            "id": campaign.id,
            "name": campaign.name,
            "state": campaign.state,
            "dry_run": campaign.dry_run,
            "ab_test": campaign.ab_test,
            "last_error": campaign.last_error,
            "starts": schedule.start_date.isoformat()
            if schedule and schedule.start_date
            else None,
            "progress": campaign_progress(session, campaign.id),
            "variants": variant_performance(session, campaign.id),
        },
        "queued": queued_campaigns(session),
        # Follow-ups are not campaign work and the screen could not say so.
        #
        # `active_campaign` is null for a paused campaign, which the dashboard
        # renders as "Nothing running" - while the worker happily sends
        # follow-ups, because `_tick` runs them before it ever looks at a
        # campaign and they are gated on the recipient, not on campaign state.
        # So a paused campaign sent fifty messages under a heading saying
        # nothing was happening.
        "followups_sending": {
            "sent_today": followup_sends_today(session, now.date()),
            # Said plainly, because the two facts are genuinely independent and
            # reading one as the other is what made this confusing.
            "note": (
                "Follow-ups go to people already contacted and run whether or not "
                "a campaign is active - pausing a campaign does not stop them."
            ),
        },
        # --- charts ----------------------------------------------------------
        # Served with the rest of the page rather than from their own endpoint:
        # they are read on every refresh, and a second round trip would let the
        # numbers above and the picture below disagree by one poll interval.
        #
        # No `variants` here any more. The dashboard's copy of that chart was
        # removed - only the one on Stats narrows with the filters, so the pair
        # could report different numbers for one campaign - and this was left
        # building it anyway, running `variant_performance` on every fifteen
        # second poll for a series nothing drew. The active campaign's own
        # variants, further down, are still read.
        "charts": {
            "daily": daily_activity(session, days=30),
            "statuses": status_breakdown(session, by_status),
        },
        # --- follow-ups and health ------------------------------------------
        "followups": followup_counts(session, datetime.now()),
        "health": {
            "ready": not problems,
            "problems": problems,
            # Separate from ``problems`` and excluded from ``ready``: these are
            # things to know about, not things that stop a send.
            "warnings": warnings,
            "worker_running": bool(worker and worker.running),
            "worker_error": worker.last_error if worker else "",
            "notify_backend": (
                runtime.dispatcher.backend_name if runtime.dispatcher else settings.notify_backend
            ),
            # Alerts raised, retried, and never delivered. Zero almost always,
            # and the one number that says the alerting itself is broken - which
            # is otherwise the least visible failure in the product, because a
            # silent channel looks exactly like a quiet week.
            "undelivered_alerts": undelivered_alerts(session),
            "imap_enabled": settings.imap_enabled,
            # The last scan that *ran*, not the last reply it happened to find.
            # Reading "reply.received" meant that with no replies ever matched -
            # which is the normal state for weeks - the dashboard reported the
            # inbox as never scanned, while the job had been running every
            # fifteen minutes. That is the number you check first when a reply
            # does not show up, and it was the one number that could not be
            # trusted.
            "last_inbox_scan": (
                scan.isoformat(timespec="seconds")
                if (scan := last_event(session, "inbox.scanned")) is not None
                else None
            ),
        },
        # Fifteen rows, and the inbox scanner writes one every fifteen minutes
        # whether or not it found anything - four an hour, guaranteed, forever.
        # A reply notice was pushed off the bottom of this list within four
        # hours, which is exactly how a reply that had been recorded became a
        # reply nobody could find.
        #
        # A scan that found something or failed still shows; one that ran and
        # read nothing is `health.last_inbox_scan` above, which is where you
        # look for it. Excluded in SQL rather than by over-fetching and
        # filtering: ninety-six heartbeats a day outrun any fixed over-fetch.
        "events": [
            {
                "ts": e.ts.isoformat() if e.ts else None,
                "level": e.level,
                "kind": e.kind,
                "message": e.message,
            }
            for e in recent_events(session, limit=15, exclude_levels=(DEBUG,))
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
def put_suppression(
    session: SessionDep, settings: SettingsDep, payload: SuppressionBody
) -> dict[str, Any]:
    """Replace the blacklist file and import it.

    The file is a bulk-editing convenience; the ``blocklist`` table is the
    source of truth, so saving here imports every line and blocks matching
    recipients immediately rather than waiting until the moment of sending.
    """
    path = settings.suppression_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload.content, encoding="utf-8")

    imported = blocklist.import_file(session, path)
    applied = blocklist.apply_all(session)
    return {
        "path": str(path),
        "entries": len(blocklist.entries(session)),
        "imported": imported,
        "recipients_blocked": applied,
    }
