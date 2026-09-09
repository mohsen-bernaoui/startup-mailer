"""Template listing and editing."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy import update as sa_update
from sqlalchemy.orm import Session

from app.api.deps import SessionDep, SettingsDep
from app.db.models import Campaign, CampaignState, QueueEntry, Send, Template
from app.db.repositories import record_event
from app.sending import linter, selftest
from app.sending.templates import (
    MOCK_EMAIL,
    approval_state,
    company_from_domain,
    content_hash,
    render,
    validate,
)
from app.settings import Settings

router = APIRouter(prefix="/templates", tags=["templates"])

#: What each approval state means, in the words the UI shows.  Kept beside the
#: states themselves so the API and the screen cannot drift apart.
STATE_HINTS = {
    "approved": "Approved - live campaigns may use this.",
    "stale": "Edited after approval. Send it to yourself again and re-approve.",
    "tested": "Sent to you, not yet approved. Read it, then approve.",
    "untested": "Never sent to you. Live campaigns are blocked until it is.",
}


def _serialise(template: Template) -> dict[str, Any]:
    state = approval_state(template)
    return {
        "id": template.id,
        "name": template.name,
        "variant": template.variant,
        "step": template.step,
        "subject": template.subject,
        "body": template.body,
        "active": template.active,
        "kind": "initial" if template.step == 0 else f"follow-up {template.step}",
        "approval": {
            "state": state,
            "hint": STATE_HINTS[state],
            "usable": state == "approved",
            "test_sent_at": (
                template.test_sent_at.isoformat(timespec="seconds")
                if template.test_sent_at
                else None
            ),
            "test_sent_to": template.test_sent_to,
            "approved_at": (
                template.approved_at.isoformat(timespec="seconds")
                if template.approved_at
                else None
            ),
        },
    }


@router.get("")
def list_templates(session: SessionDep) -> dict[str, Any]:
    templates = list(
        session.execute(select(Template).order_by(Template.step, Template.variant)).scalars()
    )
    return {"templates": [_serialise(t) for t in templates]}


class TemplateBody(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    subject: str = Field(min_length=1)
    body: str = Field(min_length=1)
    variant: str = Field(default="a", min_length=1, max_length=16)
    step: int = Field(default=0, ge=0, le=5)
    active: bool = True


class TemplateCreate(TemplateBody):
    """A new template starts switched off.

    An active step-0 template joins the set every A/B campaign must have
    approved, so a half-written draft would block approval of every campaign the
    moment it was saved. Write it, send it to yourself, approve it, then activate
    - the same order the rest of the product already insists on.
    """

    active: bool = False


def _unreachable_step_warning(step: int, settings: Settings) -> str:
    """Say so when a follow-up sits past the last configured offset.

    ``step`` may be up to 5, but only ``1..len(FOLLOWUP_DAYS)`` are ever looked
    up. Not refused - the offsets are configuration, and a step-3 template
    becomes live the day a third offset is added - but silence would leave you
    waiting for a message that was never scheduled.
    """
    offsets = settings.followup_offsets()
    if step <= len(offsets):
        return ""
    return (
        f"FOLLOWUP_DAYS is currently {settings.followup_days}, so only follow-up "
        f"steps 1 to {len(offsets)} are ever sent. Saved, but nothing will use "
        f"step {step} until another offset is configured."
    )


def _clash(session: Session, name: str, *, exclude_id: int | None = None) -> Template | None:
    """Another template already holding this name.

    ``templates.name`` is unique. ``create`` always checked; ``update`` did not,
    so renaming onto an existing name raised IntegrityError during dependency
    teardown - after the handler had returned - and surfaced as a 500.
    """
    query = select(Template).where(Template.name == name)
    if exclude_id is not None:
        query = query.where(Template.id != exclude_id)
    return session.execute(query).scalars().first()


@router.post("")
def create(
    session: SessionDep, settings: SettingsDep, payload: TemplateCreate
) -> dict[str, Any]:
    """Write a new message.

    Validated the same way an edit is: rendering uses ``StrictUndefined``, so a
    template referring to a variable that does not exist raises at send time.
    ``update`` has always checked this and ``create`` never did, which let an
    unrenderable template into the database - where a *follow-up* would fail
    quietly, cancelled by the worker rather than reported.
    """
    if _clash(session, payload.name) is not None:
        raise HTTPException(status_code=409, detail=f"template {payload.name!r} already exists")

    candidate = Template(
        name=payload.name, subject=payload.subject, body=payload.body, step=payload.step
    )
    error = validate(candidate, settings)
    if error:
        raise HTTPException(status_code=422, detail=f"template does not render: {error}")

    template = Template(**payload.model_dump())
    session.add(template)
    session.flush()
    return {**_serialise(template), "warning": _unreachable_step_warning(payload.step, settings)}


@router.put("/{template_id}")
def update(
    session: SessionDep, settings: SettingsDep, template_id: int, payload: TemplateBody
) -> dict[str, Any]:
    """Update a template, refusing one that cannot render.

    Rendering uses ``StrictUndefined``: an unknown variable raises at send time,
    inside the worker, on every tick. Catching it here is the difference between
    a 422 and a sender that stops working until someone reads the logs.
    """
    template = session.get(Template, template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="template not found")

    if _clash(session, payload.name, exclude_id=template_id) is not None:
        raise HTTPException(status_code=409, detail=f"template {payload.name!r} already exists")

    candidate = Template(
        name=payload.name, subject=payload.subject, body=payload.body, step=payload.step
    )
    error = validate(candidate, settings)
    if error:
        raise HTTPException(status_code=422, detail=f"template does not render: {error}")

    # Captured before the write: approval is of specific words, so an edit that
    # changes them revokes it. Comparing hashes rather than revoking on every
    # save means renaming a template, or toggling it off, keeps its approval -
    # neither changes a character of what a recipient reads.
    was = content_hash(template)
    for field, value in payload.model_dump().items():
        setattr(template, field, value)
    if content_hash(template) != was:
        selftest.revoke(session, template, "the wording changed")
    return {**_serialise(template), "warning": _unreachable_step_warning(payload.step, settings)}


@router.delete("/{template_id}")
def delete(session: SessionDep, template_id: int) -> dict[str, Any]:
    """Remove a template you no longer want.

    Refused in two cases, each for a reason worth keeping:

    * **It has been sent.** The send log answers "which pitch did this company
      get, and did they reply?", and it cannot be reconstructed. Deleting the
      template would leave rows pointing at nothing.
    * **A live campaign uses it.** Deleting it out from under a queued or running
      campaign leaves the worker with no message to send.

    Deactivating is always available instead, and does what deletion is usually
    wanted for: an inactive template is never sent and never blocks a campaign.
    """
    template = session.get(Template, template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="template not found")

    sent = session.execute(
        select(func.count(Send.id)).where(Send.template_id == template_id)
    ).scalar_one()
    if sent:
        raise HTTPException(
            status_code=409,
            detail=f"'{template.name}' has been used for {sent} message(s), so deleting it "
            "would break the send log. Switch it off instead - an inactive template is "
            "never sent and never blocks a campaign.",
        )

    live = session.execute(
        select(Campaign.id, Campaign.name)
        .where(
            Campaign.template_id == template_id,
            Campaign.state.notin_((CampaignState.DONE.value, CampaignState.STOPPED.value)),
        )
        .limit(1)
    ).first()
    if live is not None:
        raise HTTPException(
            status_code=409,
            detail=f"campaign #{live[0]} '{live[1]}' still uses '{template.name}'. "
            "Point it at another message first, or stop it.",
        )

    # Queue rows are nullable and only matter for a campaign still to run, which
    # the check above already covers; clearing them keeps the delete from
    # tripping the foreign key on a finished campaign's leftovers.
    session.execute(
        sa_update(QueueEntry)
        .where(QueueEntry.template_id == template_id)
        .values(template_id=None)
    )
    session.execute(
        sa_update(Campaign)
        .where(Campaign.template_id == template_id)
        .values(template_id=None)
    )

    name = template.name
    session.delete(template)
    record_event(session, "template.deleted", f"Template '{name}' deleted")
    session.flush()
    return {"deleted": name}


@router.post("/{template_id}/test")
def send_test(session: SessionDep, settings: SettingsDep, template_id: int) -> dict[str, Any]:
    """Mail the template to yourself, rendered against mock data.

    The real renderer, the real assembly, the real CV - only the recipient and a
    ``[TEST]`` subject marker differ, so what arrives is what a company gets.
    """
    template = session.get(Template, template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="template not found")
    try:
        result = selftest.send_test(session, template, settings)
    except selftest.SelfTestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "sent_to": result.to,
        "subject": result.subject,
        "attached": result.attached,
        "mock_recipient": MOCK_EMAIL,
        "template": _serialise(template),
        "next": "Read it, then press Approve. Live campaigns stay blocked until you do.",
    }


@router.post("/{template_id}/approve")
def approve(session: SessionDep, template_id: int) -> dict[str, Any]:
    """Record that you read the test and the wording is good to send."""
    template = session.get(Template, template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="template not found")
    try:
        selftest.approve(session, template)
    except selftest.SelfTestError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _serialise(template)


@router.post("/{template_id}/revoke")
def revoke(session: SessionDep, template_id: int) -> dict[str, Any]:
    """Withdraw approval by hand, without editing the template."""
    template = session.get(Template, template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="template not found")
    selftest.revoke(session, template, "withdrawn by hand")
    return _serialise(template)


@router.post("/{template_id}/render")
def render_preview(
    session: SessionDep, settings: SettingsDep, template_id: int, email: str = "rh@example.tn"
) -> dict[str, Any]:
    """Render against an arbitrary address, for editing without a campaign."""
    template = session.get(Template, template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="template not found")
    rendered = render(template, email, settings)
    return {
        "to": email,
        "company": company_from_domain(email.split("@")[-1]),
        "subject": rendered.subject,
        "body": rendered.body,
        # Scored here, on the rendered text, because that is the only place the
        # real message exists: `{% if company %}` is not four words, and a count
        # taken off the template source reads both branches of every conditional.
        #
        # This product measures the sending exhaustively and measured nothing
        # about the messages, which is the one input fully under your control.
        "score": linter.score(
            rendered.subject,
            rendered.body,
            sender_name=settings.sender_name,
            step=template.step,
        ),
    }
