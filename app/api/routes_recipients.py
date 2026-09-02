"""The recipient browser: search, filter, individual picks, triage."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.deps import SessionDep
from app.db.models import Recipient, RecipientStatus, Source
from app.db.repositories import (
    UNREACHABLE,
    RecipientFilter,
    count_recipients,
    list_recipients,
    record_event,
)
from app.sending import followups

router = APIRouter(prefix="/recipients", tags=["recipients"])

MAX_PAGE_SIZE = 500


def _serialise(recipient: Recipient, source_names: dict[int, str]) -> dict[str, Any]:
    return {
        "id": recipient.id,
        "email": recipient.email,
        "domain": recipient.domain,
        "local_part": recipient.local_part,
        "quality": recipient.quality,
        "status": recipient.status,
        "source": source_names.get(recipient.source_id or -1, ""),
        "raw": recipient.raw,
        "repair_rule": recipient.repair_rule,
        "suspect_reason": recipient.suspect_reason,
        "triage_note": recipient.triage_note,
        # The UI greys these out and refuses to select them.
        "selectable": recipient.status not in UNREACHABLE,
    }


@router.get("")
def search(
    session: SessionDep,
    source: str | None = None,
    quality: list[str] | None = Query(default=None),
    status: list[str] | None = Query(default=None),
    domain: str | None = None,
    local_part: str | None = None,
    q: str | None = None,
    include_contacted: bool = False,
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=100, ge=1, le=MAX_PAGE_SIZE),
) -> dict[str, Any]:
    filters = RecipientFilter(
        source=source,
        quality=quality or [],
        status=status or [],
        domain=domain,
        local_part=local_part,
        search=q,
        exclude_contacted=not include_contacted,
    )
    total = count_recipients(session, filters)
    rows = list_recipients(session, filters, limit=per_page, offset=(page - 1) * per_page)
    source_names = dict(session.execute(select(Source.id, Source.filename)).tuples().all())
    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": max(1, -(-total // per_page)),
        "filters": filters.to_payload(),
        "recipients": [_serialise(r, source_names) for r in rows],
    }


class BulkAction(BaseModel):
    emails: list[str] = Field(min_length=1, max_length=5000)
    action: Literal["block", "unblock", "recontact"]
    confirm: str = ""


@router.post("/bulk")
def bulk(session: SessionDep, payload: BulkAction) -> dict[str, Any]:
    """Block, unblock, or deliberately re-open an already-contacted address.

    ``recontact`` requires typing the address back, because it is the one action
    here that can result in someone being mailed twice.
    """
    emails = [e.strip().lower() for e in payload.emails if e.strip()]
    recipients = list(
        session.execute(select(Recipient).where(Recipient.email.in_(emails))).scalars()
    )
    if not recipients:
        raise HTTPException(status_code=404, detail="no matching recipients")

    if payload.action == "recontact":
        if len(recipients) != 1:
            raise HTTPException(
                status_code=400, detail="re-contact works on one address at a time"
            )
        if payload.confirm.strip().lower() != recipients[0].email:
            raise HTTPException(
                status_code=400,
                detail=f"type {recipients[0].email} to confirm re-contacting them",
            )

    changed = 0
    for recipient in recipients:
        if payload.action == "block":
            recipient.status = RecipientStatus.BLOCKED.value
            followups.cancel_for(session, recipient.id, "manually blocked")
        elif payload.action == "unblock":
            if recipient.status == RecipientStatus.BLOCKED.value:
                recipient.status = RecipientStatus.NEW.value
        else:
            recipient.status = RecipientStatus.NEW.value
        changed += 1

    record_event(
        session,
        f"recipients.{payload.action}",
        f"{changed} recipient(s) {payload.action}ed",
        payload={"emails": emails[:20]},
    )
    return {"changed": changed, "action": payload.action}


class TriageDecision(BaseModel):
    decision: Literal["approve", "reject", "fix"]
    corrected_email: str = ""
    note: str = ""


@router.get("/suspects")
def suspects(
    session: SessionDep,
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=100, ge=1, le=MAX_PAGE_SIZE),
) -> dict[str, Any]:
    """Everything the extractor could not confidently resolve.

    Shown with the original damaged string next to our reading of it, so a
    decision takes a glance rather than an investigation.
    """
    filters = RecipientFilter(quality=["suspect", "repaired"], exclude_contacted=True)
    total = count_recipients(session, filters)
    rows = list_recipients(session, filters, limit=per_page, offset=(page - 1) * per_page)
    source_names = dict(session.execute(select(Source.id, Source.filename)).tuples().all())
    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "recipients": [_serialise(r, source_names) for r in rows],
    }


@router.post("/{recipient_id}/triage")
def triage(session: SessionDep, recipient_id: int, decision: TriageDecision) -> dict[str, Any]:
    """Record a human decision about a suspect address.

    The decision sticks: :mod:`app.extract.ingest` will not overwrite an address
    that carries a triage note, so re-running extraction never re-asks.
    """
    recipient = session.get(Recipient, recipient_id)
    if recipient is None:
        raise HTTPException(status_code=404, detail="recipient not found")

    if decision.decision == "approve":
        recipient.quality = "clean"
        recipient.suspect_reason = ""
        recipient.triage_note = decision.note or "approved manually"
    elif decision.decision == "reject":
        recipient.status = RecipientStatus.BLOCKED.value
        recipient.triage_note = decision.note or "rejected in triage"
    else:
        corrected = decision.corrected_email.strip().lower()
        if "@" not in corrected:
            raise HTTPException(status_code=400, detail="corrected_email must be an address")
        clash = (
            session.execute(select(Recipient).where(Recipient.email == corrected))
            .scalars()
            .first()
        )
        if clash is not None and clash.id != recipient.id:
            raise HTTPException(
                status_code=409, detail=f"{corrected} already exists as recipient {clash.id}"
            )
        recipient.email = corrected
        recipient.local_part, recipient.domain = corrected.split("@", 1)
        recipient.quality = "clean"
        recipient.suspect_reason = ""
        recipient.triage_note = decision.note or "corrected manually"

    return {"id": recipient.id, "email": recipient.email, "quality": recipient.quality,
            "status": recipient.status}
