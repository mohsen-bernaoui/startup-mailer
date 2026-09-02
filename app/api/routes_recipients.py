"""The recipient browser: search, filter, individual picks, triage."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app import blocklist
from app.api.deps import SessionDep
from app.db.models import Followup, Recipient, RecipientSource, RecipientStatus, Send, Source
from app.db.repositories import (
    UNREACHABLE,
    RecipientFilter,
    count_recipients,
    list_recipients,
    record_event,
)
from app.extract.tlds import is_tld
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
        "triage_decision": recipient.triage_decision,
        # Why this address is blocked.  Written since the opt-out fix and read
        # by nothing until now, so a wrongly blocked company stayed invisible.
        "optout_phrase": recipient.optout_phrase,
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
    reason: str = ""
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
            # Goes on the blacklist, not just this row, so it survives
            # re-extraction and shows up with a reason.
            blocklist.block_recipient(
                session, recipient, reason=payload.reason or "blocked manually"
            )
            followups.cancel_for(session, recipient.id, "manually blocked")
        elif payload.action == "unblock":
            blocklist.remove(session, recipient.email)
            if recipient.status == RecipientStatus.BLOCKED.value:
                recipient.status = RecipientStatus.NEW.value
                recipient.optout_phrase = ""
        else:
            # Re-contact: the next send is recorded under its own step, so the
            # duplicate guard stays absolute for accidents while a deliberate
            # second message is logged as one.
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
    decision: Literal["approve", "reject", "fix", "restore"]
    corrected_email: str = ""
    note: str = ""


def _blocked_by_triage_only(session: Any, recipient: Recipient) -> str:
    """``""`` when a triage decision may lift this block, otherwise the reason it
    may not.

    A dropped address and a blacklisted one both sit at ``BLOCKED``, and undoing
    a triage drop must never quietly undo either of the two decisions that are
    not triage's to reverse: an explicit blacklist entry, and someone replying to
    ask not to be contacted. Restoring an opt-out would mail a person who said no.
    """
    if recipient.optout_phrase:
        return (
            f"{recipient.email} asked not to be contacted "
            f'("{recipient.optout_phrase}"). That is not a triage decision to undo.'
        )
    entry = blocklist.find(session, recipient.email)
    if entry is not None:
        return (
            f"{recipient.email} is on the blacklist ({entry.describe()}). "
            "Lift it on the Blacklist screen if that is what you want."
        )
    return ""


#: Addresses whose domain was truncated inside the source PDF. Nothing can
#: recover them, and 2,767 of the corpus's 3,505 flagged rows are these - so
#: listing them alongside the 738 that a person can actually resolve made the
#: screen useless. Hidden unless asked for.
UNRECOVERABLE_REASONS = ("no-dot-in-domain", "at-count", "empty-domain")


@router.get("/suspects")
def suspects(
    session: SessionDep,
    reason: str | None = None,
    include_unrecoverable: bool = False,
    decided: Literal["dropped", "kept", "fixed", "any"] | None = None,
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=100, ge=1, le=MAX_PAGE_SIZE),
) -> dict[str, Any]:
    """Addresses the extractor could not confidently resolve.

    Shown with the original damaged string next to our reading of it, so a
    decision takes a glance rather than an investigation.

    ``decided`` looks at what has already been reviewed instead of what is
    waiting. Without it a decision was final in practice: a dropped address left
    the only screen that listed it, so a mis-drop or a typo in a correction could
    not be found again, let alone undone. Omitted, the behaviour is exactly as
    before - the queue of undecided addresses.
    """
    if decided:
        # Reviewed rows are excluded from the default view by both the note and
        # the status, so looking at them means dropping both filters. The quality
        # filter goes too: a corrected address is `clean` now, and it is
        # precisely the one you may want to correct again.
        base = select(Recipient).where(Recipient.triage_decision != "")
        if decided != "any":
            base = base.where(Recipient.triage_decision == decided)
    else:
        base = select(Recipient).where(
            Recipient.quality.in_(("suspect", "repaired")),
            Recipient.status.notin_(UNREACHABLE),
            Recipient.triage_note == "",
        )
    if reason:
        base = base.where(Recipient.suspect_reason == reason)
    elif not include_unrecoverable and not decided:
        base = base.where(Recipient.suspect_reason.notin_(UNRECOVERABLE_REASONS))

    total = int(
        session.execute(
            base.order_by(None).with_only_columns(func.count(Recipient.id))
        ).scalar_one()
    )
    rows = list(
        session.execute(
            base.order_by(Recipient.email).limit(per_page).offset((page - 1) * per_page)
        ).scalars()
    )
    source_names = dict(session.execute(select(Source.id, Source.filename)).tuples().all())

    # Counts per reason, so the filter can show what is behind each option and
    # how much of the pile is beyond help.
    breakdown = dict(
        session.execute(
            select(Recipient.suspect_reason, func.count(Recipient.id))
            .where(
                Recipient.quality.in_(("suspect", "repaired")),
                Recipient.status.notin_(UNREACHABLE),
                Recipient.triage_note == "",
            )
            .group_by(Recipient.suspect_reason)
        )
        .tuples()
        .all()
    )
    unrecoverable = sum(breakdown.get(r, 0) for r in UNRECOVERABLE_REASONS)

    # How much has been reviewed, and how much of that was dropped. Reported
    # always, so the filter can offer "show me what I dropped" with a real count
    # beside it rather than an option that might lead to an empty screen.
    reviewed = dict(
        session.execute(
            select(Recipient.triage_decision, func.count(Recipient.id))
            .where(Recipient.triage_decision != "")
            .group_by(Recipient.triage_decision)
        )
        .tuples()
        .all()
    )

    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": max(1, -(-total // per_page)),
        "actionable": sum(breakdown.values()) - unrecoverable,
        "unrecoverable": unrecoverable,
        "decided": decided,
        "reviewed": {
            "dropped": reviewed.get("dropped", 0),
            "kept": reviewed.get("kept", 0),
            "fixed": reviewed.get("fixed", 0),
            "total": sum(reviewed.values()),
        },
        "breakdown": [
            {
                "reason": key or "repaired",
                "count": value,
                "recoverable": key not in UNRECOVERABLE_REASONS,
            }
            for key, value in sorted(breakdown.items(), key=lambda kv: -kv[1])
        ],
        "recipients": [_serialise(r, source_names) for r in rows],
    }


@router.get("/{recipient_id}")
def detail(session: SessionDep, recipient_id: int) -> dict[str, Any]:
    """One address, with everything that has happened to it.

    Nothing previously answered "when did I write to this company and what came
    back?", although the sends and follow-up tables held it all along.
    """
    recipient = session.get(Recipient, recipient_id)
    if recipient is None:
        raise HTTPException(status_code=404, detail="recipient not found")

    source_names = dict(session.execute(select(Source.id, Source.filename)).tuples().all())
    sends = list(
        session.execute(
            select(Send).where(Send.recipient_id == recipient_id).order_by(Send.sent_at)
        ).scalars()
    )
    followup_rows = list(
        session.execute(
            select(Followup).where(Followup.recipient_id == recipient_id).order_by(Followup.step)
        ).scalars()
    )
    appears_in = list(
        session.execute(
            select(Source.filename)
            .join(RecipientSource, RecipientSource.source_id == Source.id)
            .where(RecipientSource.recipient_id == recipient_id)
            .order_by(Source.filename)
        ).scalars()
    )
    block = blocklist.find(session, recipient.email)

    return {
        **_serialise(recipient, source_names),
        "appears_in": appears_in,
        "blocked_by": block.describe() if block else None,
        "sends": [
            {
                "step": s.step,
                "status": s.status,
                "sent_at": s.sent_at.isoformat() if s.sent_at else None,
                "campaign_id": s.campaign_id,
                "response": s.smtp_response[:200],
            }
            for s in sends
        ],
        "followups": [
            {
                "step": f.step,
                "due_at": f.due_at.isoformat() if f.due_at else None,
                "sent_at": f.sent_at.isoformat() if f.sent_at else None,
                "cancelled_at": f.cancelled_at.isoformat() if f.cancelled_at else None,
                "cancel_reason": f.cancel_reason,
            }
            for f in followup_rows
        ],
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

    warning = ""
    if decision.decision == "approve":
        recipient.quality = "clean"
        recipient.suspect_reason = ""
        recipient.triage_note = decision.note or "approved manually"
        recipient.triage_decision = "kept"
    elif decision.decision == "reject":
        recipient.status = RecipientStatus.BLOCKED.value
        recipient.triage_note = decision.note or "rejected in triage"
        recipient.triage_decision = "dropped"
    elif decision.decision == "restore":
        # Putting back something dropped by mistake. Previously impossible: the
        # address left the only screen that listed it and there was no way back.
        refusal = _blocked_by_triage_only(session, recipient)
        if refusal:
            raise HTTPException(status_code=409, detail=refusal)
        if recipient.status == RecipientStatus.BLOCKED.value:
            recipient.status = RecipientStatus.NEW.value
        recipient.triage_note = ""
        recipient.triage_decision = ""
        record_event(
            session,
            "triage.restored",
            f"{recipient.email} put back into the list",
            payload={"recipient_id": recipient.id},
        )
    else:
        corrected = decision.corrected_email.strip().lower()
        if "@" not in corrected or corrected.startswith("@") or corrected.endswith("@"):
            raise HTTPException(
                status_code=400,
                detail="a corrected address needs a local part and a domain, like rh@company.tn",
            )
        clash = (
            session.execute(select(Recipient).where(Recipient.email == corrected))
            .scalars()
            .first()
        )
        if clash is not None and clash.id != recipient.id:
            raise HTTPException(
                status_code=409, detail=f"{corrected} already exists as recipient {clash.id}"
            )
        # Correcting an address you had dropped is a change of mind about the
        # drop, so it comes back into the list - but only if the block came from
        # triage, never if it came from the blacklist or an opt-out.
        if recipient.status == RecipientStatus.BLOCKED.value:
            refusal = _blocked_by_triage_only(session, recipient)
            if refusal:
                raise HTTPException(status_code=409, detail=refusal)
            recipient.status = RecipientStatus.NEW.value
        recipient.email = corrected
        recipient.local_part, recipient.domain = corrected.split("@", 1)
        recipient.quality = "clean"
        recipient.suspect_reason = ""
        recipient.triage_note = decision.note or "corrected manually"
        recipient.triage_decision = "fixed"
        warning = _undeliverable_warning(corrected)

    return {"id": recipient.id, "email": recipient.email, "quality": recipient.quality,
            "status": recipient.status, "triage_decision": recipient.triage_decision,
            "warning": warning}


def _undeliverable_warning(email: str) -> str:
    """Say so when a saved address cannot resolve, without refusing it.

    Accepting a correction marks the address ``clean``, which makes it
    selectable and therefore mailable. Pressing Save on an unedited row is the
    easy mistake - it looks like confirming, and it silently promotes something
    like ``emk@demoisp.industrie`` into the send list, where it hard-bounces and
    costs exactly the sender reputation this application exists to protect.

    A warning rather than a rejection: an internal or newly delegated domain is
    the operator's call, not this function's.
    """
    domain = email.split("@", 1)[1] if "@" in email else ""
    if "." not in domain:
        return f"{email} has no dot in its domain, so it cannot be delivered."
    label = domain.rsplit(".", 1)[-1]
    if not is_tld(label):
        return (
            f'"{label}" is not a real top-level domain, so {email} will almost '
            "certainly bounce. Saved anyway - drop it if that was not intended."
        )
    return ""
