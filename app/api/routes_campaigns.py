"""The campaign wizard: selection, schedule, preview, approve, control."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime
from typing import Any, Literal

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sse_starlette.sse import EventSourceResponse

from app.api.deps import SessionDep, SettingsDep, runtime
from app.campaigns import service
from app.campaigns.materialize import queue_preview
from app.campaigns.schedule import ScheduleError, ScheduleRequest
from app.campaigns.selection import resolve_selection
from app.db.models import (
    Campaign,
    CampaignState,
    Recipient,
    RecipientSource,
    RecipientStatus,
    SelectionMode,
    Source,
)
from app.db.repositories import (
    UNREACHABLE,
    campaign_outcome,
    campaign_progress,
    recent_bounce_rate,
    record_event,
    source_summary,
)
from app.extract import manual
from app.extract.build import SourceResult
from app.extract.readers import UnsupportedFormat
from app.maintenance import auto_resume_refusal, last_pause
from app.sending import policy
from app.sending.broadcast import MAX_SUBSCRIBERS, broadcaster
from app.sending.scheduler import SUSTAINED_WINDOW_DAYS
from app.sending.smtp_client import build_message, write_preview
from app.sending.templates import approval_state, render
from app.settings import get_settings

router = APIRouter(prefix="/campaigns", tags=["campaigns"])

PREVIEW_SAMPLE_SIZE = 3


def _rates(session: Any) -> tuple[tuple[int, int], tuple[int, int]]:
    """The hourly and sustained bounce windows, once per request.

    Both are properties of the account rather than of any one campaign, and
    `list_campaigns` serialises every campaign there is - so computing them
    per row meant the same two aggregates run once for each paused campaign on
    a list that the screen polls. `session.info` is per-request, which is
    exactly the lifetime this answer is good for.
    """
    cached: tuple[tuple[int, int], tuple[int, int]] | None = session.info.get("bounce_rates")
    if cached is None:
        cached = (
            recent_bounce_rate(session),
            recent_bounce_rate(session, days=SUSTAINED_WINDOW_DAYS),
        )
        session.info["bounce_rates"] = cached
    return cached


def _paused_at(session: Any, campaign: Campaign) -> str | None:
    """When the pause reason on this campaign was written.

    The sentence is frozen at the moment the guard fired, which is correct - it
    records the decision that was actually made. Presenting it without a date is
    what made it read as a live measurement.
    """
    if campaign.state != CampaignState.PAUSED.value or not campaign.last_error:
        return None
    event = last_pause(session, campaign.id)
    return event.ts.isoformat(timespec="seconds") if event else None


def _bounce_now(session: Any, campaign: Campaign) -> dict[str, Any] | None:
    """The sustained window as it reads *now*, for a paused campaign.

    Through `recent_bounce_rate`, the same function the guard calls, so the
    screen cannot quote a number the worker would disagree with.
    """
    if campaign.state != CampaignState.PAUSED.value or not campaign.last_error:
        return None
    bounced, contacted = _rates(session)[1]
    return {
        "bounced": bounced,
        "contacted": contacted,
        "rate": round(bounced / contacted, 4) if contacted else 0.0,
        "window_days": SUSTAINED_WINDOW_DAYS,
    }


def _resume_refusal(session: Any, campaign: Campaign) -> str | None:
    """Why auto-resume will not clear this pause, or ``None`` if it would.

    The maintenance job's own function, not a second copy of the rule: two
    implementations is how the screen would start promising a resume that the
    worker then refuses every ten minutes in silence.
    """
    if campaign.state != CampaignState.PAUSED.value:
        return None
    if not get_settings().auto_resume_enabled:
        return "automatic resume is switched off in .env"

    hourly, sustained = _rates(session)
    return (
        auto_resume_refusal(session, campaign, policy.HealthLimits(), hourly, sustained)
        or None
    )


def _serialise(session: Any, campaign: Campaign) -> dict[str, Any]:
    schedule = campaign.schedule
    return {
        "id": campaign.id,
        "name": campaign.name,
        "state": campaign.state,
        "dry_run": campaign.dry_run,
        "ab_test": campaign.ab_test,
        "template_id": campaign.template_id,
        # The frontend used to re-derive this rule for itself, which is how it
        # ended up disagreeing with the backend about paused campaigns.
        "editable": campaign.state in service.EDITABLE_STATES,
        "previewed": campaign.previewed_at is not None,
        "queue_fresh": campaign.queue_built_at is not None,
        "approved_at": campaign.approved_at.isoformat() if campaign.approved_at else None,
        "created_at": campaign.created_at.isoformat() if campaign.created_at else None,
        "last_error": campaign.last_error,
        # A pause reason is a *snapshot*, written when the guard fired and never
        # recomputed, because a paused campaign never reaches the guard again.
        # Read as current it contradicts the Stats page beside it - campaign 9
        # sat for five days saying 6.3% while the same check read 2.56%.
        "paused_at": _paused_at(session, campaign),
        # What that same check reads right now, so the two are never in conflict.
        "bounce_now": _bounce_now(session, campaign),
        # Why the auto-resume job will not clear this pause, or None when it
        # would. It already computes this sentence every ten minutes and threw it
        # away at `log.debug` under LOG_LEVEL=INFO, so a campaign that can never
        # resume itself looked identical to one about to.
        "resume_refusal": _resume_refusal(session, campaign),
        "progress": campaign_progress(session, campaign.id),
        "selections": [
            {"id": s.id, "mode": s.mode, "payload": s.payload} for s in campaign.selections
        ],
        "schedule": None
        if schedule is None
        else {
            "daily_quota": schedule.daily_quota,
            "window_start": schedule.window_start,
            "window_end": schedule.window_end,
            "weekdays": schedule.weekdays,
            "delay_seconds": schedule.delay_seconds,
            "jitter": schedule.jitter,
            "batch_size": schedule.batch_size,
            "batch_pause_minutes": schedule.batch_pause_minutes,
            "per_domain_cap": schedule.per_domain_cap,
            "start_date": schedule.start_date.isoformat() if schedule.start_date else None,
            "timezone": schedule.timezone,
        },
    }


def _get(session: Any, campaign_id: int) -> Campaign:
    try:
        return service.get_campaign(session, campaign_id)
    except service.CampaignError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


class CampaignCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    template_id: int | None = None
    dry_run: bool = False
    #: Rotate through every active initial template instead of one, so the
    #: per-variant reply rate on the Stats page has something to compare.
    ab_test: bool = False


@router.get("")
def list_campaigns(session: SessionDep) -> dict[str, Any]:
    campaigns = list(
        session.execute(select(Campaign).order_by(Campaign.id.desc())).scalars()
    )
    return {"campaigns": [_serialise(session, c) for c in campaigns]}


@router.post("")
def create(session: SessionDep, payload: CampaignCreate) -> dict[str, Any]:
    campaign = service.create_campaign(session, payload.name, payload.template_id)
    campaign.dry_run = payload.dry_run
    campaign.ab_test = payload.ab_test
    return _serialise(session, campaign)


@router.get("/{campaign_id}")
def detail(session: SessionDep, campaign_id: int) -> dict[str, Any]:
    return _serialise(session, _get(session, campaign_id))


class CampaignPatch(BaseModel):
    """Every field optional: a PATCH says what changed, not what everything is.

    ``None`` means "leave it alone", which is why each has that default rather
    than the value it would take on create.
    """

    name: str | None = Field(default=None, min_length=1, max_length=128)
    template_id: int | None = None
    dry_run: bool | None = None
    ab_test: bool | None = None


@router.patch("/{campaign_id}")
def patch(session: SessionDep, campaign_id: int, payload: CampaignPatch) -> dict[str, Any]:
    """Rename a draft, repoint it at another template, toggle its flags.

    All four were previously write-once. Drafts only - a running campaign's
    settings are the ones its queue was built from, and editing them under it
    would make the list you approved a different list.
    """
    campaign = _get(session, campaign_id)
    try:
        service.update_campaign(
            session,
            campaign,
            name=payload.name,
            template_id=payload.template_id,
            dry_run=payload.dry_run,
            ab_test=payload.ab_test,
        )
    except service.CampaignError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _serialise(session, campaign)


@router.delete("/{campaign_id}")
def delete(session: SessionDep, campaign_id: int) -> dict[str, Any]:
    """Throw away a draft that has never sent.

    For the campaign created by mistake. Anything that has actually mailed
    someone is stopped, not deleted - the send log is what keeps a company from
    being contacted twice.
    """
    campaign = _get(session, campaign_id)
    try:
        name = service.delete_campaign(session, campaign)
    except service.CampaignError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"deleted": name, "id": campaign_id}


class CloneBody(BaseModel):
    name: str = ""


@router.post("/{campaign_id}/clone")
def clone(session: SessionDep, campaign_id: int, payload: CloneBody) -> dict[str, Any]:
    """Copy a campaign into a new draft.

    A stopped or finished campaign is otherwise unusable, since only drafts can
    be edited.
    """
    original = _get(session, campaign_id)
    return _serialise(session, service.clone_campaign(session, original, payload.name))


@router.get("/{campaign_id}/report")
def report(session: SessionDep, campaign_id: int) -> dict[str, Any]:
    """What this campaign produced.

    The same payload the finish and results notifications are written from, so
    the screen and the message cannot describe the same campaign differently.
    """
    _get(session, campaign_id)
    return campaign_outcome(session, campaign_id)


# --- step 1: selection -----------------------------------------------------


@router.get("/{campaign_id}/sources")
def campaign_sources(session: SessionDep, campaign_id: int) -> dict[str, Any]:
    """The files you can send, and what each would actually contribute.

    Choosing recipients meant leaving the campaign, switching to Recipients,
    setting a filter and pressing "add everything matching" - which is a fine
    way to do something precise and a poor way to do the common thing, which is
    "send this whole file".

    The counts are the honest ones. ``available`` is what would actually be
    mailed from this file today: total, minus everyone already contacted, minus
    everyone blocked, minus the suspects still in triage. Those three are broken
    out beside it rather than folded in, so a file offering 12 of 103 says why.
    """
    campaign = _get(session, campaign_id)
    chosen = {
        str(s.payload.get("source", ""))
        for s in campaign.selections
        if s.mode == SelectionMode.INCLUDE_SOURCE.value
    }
    rows = [
        {**row, "selected": row["filename"] in chosen}
        for row in source_summary(session)
        # A file whose addresses all came from somewhere else contributes
        # nothing and only makes the list longer.
        if row["total"]
    ]
    return {
        "sources": rows,
        "selected": sorted(chosen),
        "totals": {
            "files": len(rows),
            "available": sum(r["available"] for r in rows),
            "suspect": sum(r["suspect"] for r in rows),
            "blocked": sum(r["blocked"] for r in rows),
            "contacted": sum(r["contacted"] for r in rows),
        },
    }


@router.get("/{campaign_id}/suspects")
def campaign_suspects(
    session: SessionDep, campaign_id: int, source: str, limit: int = 300
) -> dict[str, Any]:
    """The doubtful addresses in one file, so they can be judged rather than
    counted.

    "Everything in this file" leaves the suspects out, which is right by default
    - nobody has looked at them. But the only ways to change your mind were to
    flip a global setting or walk the whole Triage queue, and neither answers
    the question actually being asked, which is "what are the 26 in *this* file,
    and are any of them worth having?".

    Returned with the raw string the extractor found and what it made of it,
    because that is what the judgement is made on.
    """
    _get(session, campaign_id)
    rows = list(
        session.execute(
            select(Recipient)
            .join(RecipientSource, RecipientSource.recipient_id == Recipient.id)
            .join(Source, RecipientSource.source_id == Source.id)
            .where(Source.filename == source, Recipient.quality == "suspect")
            .order_by(Recipient.email)
            .limit(limit)
        ).scalars()
    )
    already = {
        str(s.payload.get("email", ""))
        for s in _get(session, campaign_id).selections
        if s.mode == SelectionMode.INCLUDE_ONE.value
    }
    return {
        "source": source,
        "suspects": [
            {
                "id": r.id,
                "email": r.email,
                "raw": r.raw,
                "domain": r.domain,
                "reason": r.suspect_reason,
                "repair_rule": r.repair_rule,
                "decision": r.triage_decision,
                # Unreachable for a reason that outranks any review, so it is
                # shown greyed rather than hidden - "why is it not in my list"
                # deserves an answer on the screen asking the question.
                "blocked": r.status == RecipientStatus.BLOCKED.value,
                "contacted": r.status in UNREACHABLE
                and r.status != RecipientStatus.BLOCKED.value,
                "chosen": r.email in already,
            }
            for r in rows
        ],
    }


class SelectionAdd(BaseModel):
    """One selection operation.

    ``include_source`` takes a whole file, ``include_filter`` a filtered subset,
    and ``include_one`` / ``exclude_one`` an individual address - which is what
    makes hand-picking specific recipients possible.
    """

    mode: Literal["include_source", "include_filter", "include_one", "exclude_one"]
    source: str | None = None
    email: str | None = None
    filters: dict[str, Any] | None = None


@router.post("/{campaign_id}/selection")
def add_selection(
    session: SessionDep, settings: SettingsDep, campaign_id: int, payload: SelectionAdd
) -> dict[str, Any]:
    campaign = _get(session, campaign_id)
    mode = SelectionMode(payload.mode)

    if mode is SelectionMode.INCLUDE_SOURCE and not payload.source:
        raise HTTPException(status_code=400, detail="source is required for include_source")
    if mode in (SelectionMode.INCLUDE_ONE, SelectionMode.EXCLUDE_ONE):
        if not payload.email:
            raise HTTPException(status_code=400, detail="email is required for individual picks")
        # Reject an unknown address rather than storing a pick that resolves to
        # nothing - a silently ignored pick is worse than an error.
        address = payload.email.strip().lower()
        known = session.execute(
            select(Recipient.id).where(Recipient.email == address)
        ).scalars().first()
        if known is None:
            raise HTTPException(status_code=404, detail=f"{address} is not in the database")

    body: dict[str, Any] = {}
    if payload.source:
        body["source"] = payload.source
    if payload.email:
        body["email"] = payload.email.strip().lower()
    if payload.filters:
        body.update(payload.filters)

    try:
        service.add_selection(session, campaign, mode, body)
    except service.CampaignError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    _, summary = resolve_selection(
        session,
        campaign,
        include_suspect=settings.include_suspect_by_default,
        per_domain_cap=settings.max_per_domain_per_campaign,
        one_per_domain=settings.one_email_per_domain,
    )
    return {"campaign_id": campaign.id, **summary.as_dict()}


#: An uploaded list is a list of addresses, not a corpus file.  Large enough for
#: any hand-assembled spreadsheet, small enough that a mis-picked PDF cannot tie
#: the request up parsing for a minute.
MAX_UPLOAD_BYTES = 5 * 1024 * 1024


class AddressesBody(BaseModel):
    """Anything with addresses in it.

    Deliberately not a list of addresses: one, twenty separated by commas, or a
    signature block pasted out of an email all arrive as text, and the matcher
    already reads all three. Splitting on commas here would handle fewer cases
    than the parser that exists.
    """

    text: str


@router.post("/{campaign_id}/addresses")
def add_addresses(
    session: SessionDep, settings: SettingsDep, campaign_id: int, payload: AddressesBody
) -> dict[str, Any]:
    """Add typed or pasted addresses to a campaign."""
    campaign = _get(session, campaign_id)
    if not payload.text.strip():
        raise HTTPException(status_code=400, detail="no text to read addresses from")
    found = manual.from_text(payload.text, manual.known_domains(session))
    return _apply_addresses(session, settings, campaign, found)


@router.post("/{campaign_id}/addresses/file")
async def add_addresses_from_file(
    session: SessionDep, settings: SettingsDep, campaign_id: int, file: UploadFile = File(...)
) -> dict[str, Any]:
    """Add the addresses in an uploaded file.

    Every format the corpus readers handle, not only ``.txt`` and ``.csv``: the
    readers are registered already, so a spreadsheet costs nothing extra and
    refusing one would be an arbitrary rule to explain.
    """
    campaign = _get(session, campaign_id)
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="the file is empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"{file.filename} is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB",
        )
    try:
        found = manual.from_upload(
            file.filename or "upload", data, manual.known_domains(session)
        )
    except UnsupportedFormat as exc:
        # 400 with the reason, not a silent zero: a file that produced no
        # addresses because nothing could read it looks exactly like a file with
        # no addresses in it, and they need different fixes.
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _apply_addresses(session, settings, campaign, found)


def _apply_addresses(
    session: SessionDep, settings: SettingsDep, campaign: Campaign, found: SourceResult
) -> dict[str, Any]:
    try:
        outcome = service.add_addresses(session, campaign, found, settings)
    except service.CampaignError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    # Only after a resume, and only if one happened: the worker promotes a queued
    # campaign on its own schedule, and waiting up to thirty seconds to watch
    # your own edit take effect reads as a failure.
    if outcome.resumed and runtime.worker is not None:
        runtime.worker.wake()
    return {"campaign_id": campaign.id, "state": campaign.state, **outcome.as_dict()}


@router.delete("/{campaign_id}/selection")
def clear_selection(session: SessionDep, campaign_id: int) -> dict[str, str]:
    campaign = _get(session, campaign_id)
    try:
        service.clear_selections(session, campaign)
    except service.CampaignError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "cleared"}


# --- step 2: template and preview ------------------------------------------


class PreviewRequest(BaseModel):
    #: No ``template_id`` here on purpose - see the note in ``preview``.
    sample_size: int = Field(default=PREVIEW_SAMPLE_SIZE, ge=1, le=10)


@router.post("/{campaign_id}/preview")
def preview(
    session: SessionDep, settings: SettingsDep, campaign_id: int, payload: PreviewRequest
) -> dict[str, Any]:
    """Render every message this campaign will send, against real recipients.

    A campaign cannot be approved until this has run, and the written ``.eml``
    files are what prove the CV is actually attached.

    **Every** message, not just the first one. This used to render step 0 alone,
    so the follow-ups - the messages most likely to irritate somebody who did not
    answer - went to strangers having been seen by nobody, and under rotation
    only the pinned variant was ever shown. The set rendered here is
    ``templates_in_play``: the same set the approval gate demands you approve, so
    what you read and what the gate checks cannot drift apart.
    """
    campaign = _get(session, campaign_id)
    # Preview renders; it does not decide. This used to assign
    # ``campaign.template_id`` from the request body, which made "change which
    # message this campaign sends" a side effect of pressing Preview - undocumented,
    # and triggered by merely having a different item selected in the dropdown.
    # PATCH owns that now.
    in_play = service.templates_in_play(session, campaign, settings)
    if not in_play:
        raise HTTPException(status_code=400, detail="select a template first")

    # The campaign's own cap, not the global default: otherwise the preview
    # samples come from a differently-filtered set than the queue, and can show
    # recipients who will never actually be mailed.
    cap = campaign.schedule.per_domain_cap if campaign.schedule else (
        settings.max_per_domain_per_campaign
    )
    recipients, _ = resolve_selection(
        session,
        campaign,
        include_suspect=settings.include_suspect_by_default,
        per_domain_cap=cap,
        one_per_domain=settings.one_email_per_domain,
    )
    if not recipients:
        raise HTTPException(status_code=400, detail="selection is empty - nothing to preview")

    shown = recipients[: payload.sample_size]
    messages = []
    index = 0
    missing: list[str] = []
    attached: list[str] = []
    for template in in_play:
        samples = []
        # is_file, not exists: a missing bind-mount source shows up as a directory.
        resume = settings.resume_for(template.name)
        attachment = resume if resume.is_file() else None
        (attached if attachment else missing).append(str(resume))
        for recipient in shown:
            index += 1
            rendered = render(template, recipient.email, settings)
            message = build_message(
                to=recipient.email,
                subject=rendered.subject,
                body=rendered.body,
                settings=settings,
                attachment=attachment,
            )
            path = write_preview(message, settings.preview_dir / f"campaign-{campaign.id}", index)
            samples.append(
                {
                    "to": recipient.email,
                    "subject": rendered.subject,
                    "body": rendered.body,
                    "file": str(path),
                }
            )
        state = approval_state(template)
        messages.append(
            {
                "template_id": template.id,
                "name": template.name,
                "variant": template.variant,
                "step": template.step,
                "kind": "initial" if template.step == 0 else f"follow-up {template.step}",
                # When it goes out, in the words the schedule uses. A follow-up
                # rendered with no idea of when it lands reads very differently
                # from one you know arrives three weeks later.
                "when": "first message"
                if template.step == 0
                else f"{settings.followup_offsets()[template.step - 1]} days after the first",
                "approval": state,
                "usable": state == "approved",
                "samples": samples,
            }
        )

    campaign.previewed_at = campaign.previewed_at or datetime.now()
    record_event(
        session,
        "campaign.previewed",
        f"Campaign #{campaign.id} preview generated "
        f"({len(messages)} message(s) x {len(shown)} recipient(s))",
    )
    return {
        "messages": messages,
        # The initial message's samples, kept under the name the payload has
        # always used so nothing that reads it breaks.
        "samples": messages[0]["samples"],
        "attachment": attached[0] if attached else None,
        "attachment_warning": None
        if not missing
        else f"No CV found at {missing[0]} - messages would go out with no attachment.",
    }


# --- step 3: schedule ------------------------------------------------------


class ScheduleBody(BaseModel):
    daily_quota: int = Field(ge=1)
    window_start: str = "09:00"
    window_end: str = "17:00"
    weekdays: str = "mon,tue,wed,thu,fri"
    delay_seconds: int = Field(default=90, ge=1)
    jitter: float = Field(default=0.3, ge=0.0, le=0.9)
    batch_size: int = Field(default=5, ge=1)
    batch_pause_minutes: int = Field(default=15, ge=1)
    per_domain_cap: int = Field(default=2, ge=1)
    start_date: date | None = None
    timezone: str | None = None


@router.post("/{campaign_id}/schedule")
def set_schedule(
    session: SessionDep, settings: SettingsDep, campaign_id: int, payload: ScheduleBody
) -> dict[str, Any]:
    campaign = _get(session, campaign_id)
    recipients, _ = resolve_selection(
        session,
        campaign,
        include_suspect=settings.include_suspect_by_default,
        per_domain_cap=payload.per_domain_cap,
        one_per_domain=settings.one_email_per_domain,
    )
    request = ScheduleRequest(
        daily_quota=payload.daily_quota,
        window_start=payload.window_start,
        window_end=payload.window_end,
        weekdays=payload.weekdays,
        delay_seconds=payload.delay_seconds,
        jitter=payload.jitter,
        batch_size=payload.batch_size,
        batch_pause_minutes=payload.batch_pause_minutes,
        per_domain_cap=payload.per_domain_cap,
        start_date=payload.start_date,
        timezone=payload.timezone or settings.tz,
    )
    try:
        plan = service.set_schedule(session, campaign, request, settings, len(recipients))
    except ScheduleError as exc:
        # 422 rather than 500: the schedule is understood and refused, and the
        # message contains the arithmetic explaining why.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except service.CampaignError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"total": len(recipients), "plan": plan.as_dict()}


# --- queue and approval ----------------------------------------------------


@router.post("/{campaign_id}/queue")
def build_queue(session: SessionDep, settings: SettingsDep, campaign_id: int) -> dict[str, Any]:
    campaign = _get(session, campaign_id)
    try:
        return service.build_queue(session, campaign, settings)
    except service.CampaignError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/{campaign_id}/queue")
def show_queue(session: SessionDep, campaign_id: int, limit: int = 200) -> dict[str, Any]:
    _get(session, campaign_id)
    return {"queue": queue_preview(session, campaign_id, limit=limit)}


@router.get("/{campaign_id}/resume-check")
def resume_check(
    session: SessionDep, settings: SettingsDep, campaign_id: int
) -> dict[str, Any]:
    """What stands between a paused campaign and sending again.

    The same gates approval uses, so the screen can show them *before* you press
    Resume rather than as a refusal afterwards.
    """
    campaign = _get(session, campaign_id)
    check = service.check_resume(session, campaign, settings)
    return {
        "ok": check.ok,
        "problems": check.problems,
        "warnings": check.warnings,
        "total": check.total,
    }


@router.get("/{campaign_id}/approval")
def approval_check(
    session: SessionDep, settings: SettingsDep, campaign_id: int
) -> dict[str, Any]:
    campaign = _get(session, campaign_id)
    check = service.check_approval(session, campaign, settings)
    return {
        "ok": check.ok,
        "problems": check.problems,
        "warnings": check.warnings,
        "total": check.total,
        "requires_confirmation": check.requires_confirmation,
        "confirmation_hint": (
            f"type {check.confirmation_token} to confirm"
            if check.requires_confirmation
            else ""
        ),
    }


class ApproveBody(BaseModel):
    confirmation: str = ""


@router.post("/{campaign_id}/approve")
def approve(
    session: SessionDep, settings: SettingsDep, campaign_id: int, payload: ApproveBody
) -> dict[str, Any]:
    campaign = _get(session, campaign_id)
    try:
        check = service.approve(session, campaign, settings, payload.confirmation)
    except service.CampaignError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if runtime.worker is not None:
        runtime.worker.wake()
    return {"state": campaign.state, "total": check.total, "warnings": check.warnings}


# --- control ---------------------------------------------------------------


@router.post("/{campaign_id}/pause")
def pause(session: SessionDep, campaign_id: int) -> dict[str, str]:
    campaign = _get(session, campaign_id)
    try:
        service.pause(session, campaign)
    except service.CampaignError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"state": campaign.state}


@router.post("/{campaign_id}/resume")
def resume(session: SessionDep, settings: SettingsDep, campaign_id: int) -> dict[str, Any]:
    """Start a paused campaign again.

    A paused campaign is editable, so resuming is a second approval rather than
    a state flip: the same gates run, and a refusal comes back as a 409 whose
    detail lists every reason so the screen can show them at the button.
    """
    campaign = _get(session, campaign_id)
    try:
        check = service.resume(session, campaign, settings)
    except service.CampaignError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if runtime.worker is not None:
        runtime.worker.wake()
    return {"state": campaign.state, "total": check.total, "warnings": check.warnings}


@router.post("/{campaign_id}/stop")
def stop(session: SessionDep, campaign_id: int) -> dict[str, str]:
    campaign = _get(session, campaign_id)
    service.stop(session, campaign)
    return {"state": campaign.state}


@router.get("/{campaign_id}/stream")
async def stream(campaign_id: int) -> EventSourceResponse:
    """Live progress for one campaign.

    Sends a keep-alive every 15 seconds: an idle campaign between batches can go
    a quarter of an hour without an event, and proxies drop silent connections.
    """

    # Checked here rather than inside the generator: a 503 is a usable answer,
    # whereas a stream that dies on its first read looks like a network fault.
    if broadcaster.subscriber_count() >= MAX_SUBSCRIBERS:
        raise HTTPException(
            status_code=503,
            detail=f"{MAX_SUBSCRIBERS} live-activity streams are already open",
        )

    async def events() -> Any:
        async with broadcaster.subscribe() as queue:
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=15)
                except TimeoutError:
                    yield {"event": "ping", "data": "{}"}
                    continue
                # campaign_id 0 means "everything", which is what the dashboard
                # subscribes to.  Filtering it against a literal 0 meant the live
                # log matched nothing at all, because every event carries a real id.
                if campaign_id == 0 or payload.get("campaign_id") in (None, campaign_id):
                    yield {"event": payload.get("type", "message"), "data": _json(payload)}

    return EventSourceResponse(events())


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, default=str)


__all__ = ["router"]
