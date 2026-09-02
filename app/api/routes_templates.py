"""Template listing and editing."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.deps import SessionDep, SettingsDep
from app.db.models import Template
from app.sending import selftest
from app.sending.templates import (
    MOCK_EMAIL,
    approval_state,
    company_from_domain,
    content_hash,
    render,
    validate,
)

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
    variant: str = "a"
    step: int = Field(default=0, ge=0, le=5)
    active: bool = True


@router.post("")
def create(session: SessionDep, payload: TemplateBody) -> dict[str, Any]:
    clash = (
        session.execute(select(Template).where(Template.name == payload.name)).scalars().first()
    )
    if clash is not None:
        raise HTTPException(status_code=409, detail=f"template {payload.name!r} already exists")
    template = Template(**payload.model_dump())
    session.add(template)
    session.flush()
    return _serialise(template)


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
    return _serialise(template)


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
    }
