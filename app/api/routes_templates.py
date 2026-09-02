"""Template listing and editing."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.deps import SessionDep, SettingsDep
from app.db.models import Template
from app.sending.templates import company_from_domain, render, validate

router = APIRouter(prefix="/templates", tags=["templates"])


def _serialise(template: Template) -> dict[str, Any]:
    return {
        "id": template.id,
        "name": template.name,
        "variant": template.variant,
        "step": template.step,
        "subject": template.subject,
        "body": template.body,
        "active": template.active,
        "kind": "initial" if template.step == 0 else f"follow-up {template.step}",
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

    for field, value in payload.model_dump().items():
        setattr(template, field, value)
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
