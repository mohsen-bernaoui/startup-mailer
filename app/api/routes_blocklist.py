"""The blacklist: addresses and domains that must never be contacted."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app import blocklist
from app.api.deps import SessionDep, SettingsDep

router = APIRouter(prefix="/blocklist", tags=["blocklist"])


@router.get("")
def list_entries(session: SessionDep) -> dict[str, Any]:
    rows = blocklist.entries(session)
    return {
        "entries": [
            {
                "pattern": entry.pattern,
                "kind": entry.kind,
                "reason": entry.reason,
                "source": entry.source,
                "created_at": entry.created_at.isoformat() if entry.created_at else None,
            }
            for entry in rows
        ],
        "total": len(rows),
        "recipients_blocked": blocklist.blocked_count(session),
    }


class BlockBody(BaseModel):
    """``pattern`` is an address, or a bare domain to block a whole company."""

    pattern: str = Field(min_length=3, max_length=320)
    reason: str = ""


@router.post("")
def add_entry(session: SessionDep, settings: SettingsDep, payload: BlockBody) -> dict[str, Any]:
    """Blacklist an address or a domain, immediately and everywhere.

    Matching recipients are marked blocked, which removes them from the
    recipients table's selectable rows and from every campaign selection - not
    just from the final send, which is where the old suppression file acted and
    why exclusions were invisible until it was too late to notice.
    """
    try:
        entry, blocked = blocklist.add(session, payload.pattern, reason=payload.reason)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    blocklist.export_file(session, settings.suppression_file)
    return {
        "pattern": entry.pattern,
        "kind": entry.kind,
        "reason": entry.reason,
        "recipients_blocked": blocked,
    }


@router.delete("/{pattern:path}")
def remove_entry(session: SessionDep, settings: SettingsDep, pattern: str) -> dict[str, Any]:
    """Un-blacklist a pattern.

    Recipients still matched by another entry, or who asked to be left alone,
    stay blocked - lifting one entry must not silently undo a second decision.
    """
    try:
        released = blocklist.remove(session, pattern)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    blocklist.export_file(session, settings.suppression_file)
    return {"pattern": pattern, "recipients_released": released}


@router.post("/import")
def import_entries(session: SessionDep, settings: SettingsDep) -> dict[str, Any]:
    """Re-read ``data/suppression.txt``, for when it was edited by hand."""
    added = blocklist.import_file(session, settings.suppression_file)
    applied = blocklist.apply_all(session)
    return {"imported": added, "recipients_blocked": applied}
