"""Scanning the mailbox on demand.

The hourly job and the CLI could already do this; the UI could not, so after a
send there was no way to ask "has anyone replied yet?" without waiting.
"""

from __future__ import annotations

import threading
from typing import Any

from fastapi import APIRouter, HTTPException

from app.api.deps import SessionDep, SettingsDep
from app.inbox import scan_bounces, scan_replies
from app.inbox.commands import scan_commands
from app.inbox.reconcile import reconcile

router = APIRouter(prefix="/inbox", tags=["inbox"])

#: One scan at a time.  Two concurrent IMAP passes over the same week of history
#: would fight over the same recipient rows.
_scan_lock = threading.Lock()


@router.post("/reconcile")
def reconcile_endpoint(
    session: SessionDep, settings: SettingsDep, apply: bool = False
) -> dict[str, Any]:
    """Compare the Sent folder against the send log.

    Reports by default; ``apply=true`` writes the missing rows. Marking hundreds
    of people as contacted without being asked would be a worse failure than the
    one this repairs.
    """
    if not settings.imap_enabled:
        raise HTTPException(status_code=409, detail="IMAP is disabled in .env")
    if not _scan_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="a scan is already running")
    try:
        report = reconcile(session, settings, apply=apply)
    finally:
        _scan_lock.release()
    return {**report.as_dict(), "summary": report.summary()}


@router.post("/scan")
def scan(session: SessionDep, settings: SettingsDep) -> dict[str, Any]:
    """Scan for bounces and replies now.

    Runs inline rather than in the background: it takes a few seconds and the
    whole point is to see the answer.
    """
    if not settings.imap_enabled:
        raise HTTPException(status_code=409, detail="IMAP is disabled in .env")
    if not _scan_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="a scan is already running")
    try:
        bounces = scan_bounces(session, settings)
        replies = scan_replies(session, settings)
        commands = scan_commands(session, settings)
    finally:
        _scan_lock.release()

    # The summary says what the pass *did*, not only what it found. "0 new
    # replies" is the same sentence whether the scanner read four hundred
    # messages or could not reach the mailbox at all, and telling those apart is
    # the whole reason to press this button.
    detail = [replies.summary()]
    if replies.discarded:
        detail.append(
            "Ignored as automatic: "
            + ", ".join(f"{d['email']} ({d['reason']})" for d in replies.discarded[:5])
        )
    if replies.unmatched:
        detail.append(
            f"{len(replies.unmatched)} sender(s) we have never written to, so nothing "
            "was matched to them: " + ", ".join(replies.unmatched[:5])
        )

    if commands.applied or commands.refused:
        detail.append(commands.summary())

    return {
        "bounces": bounces.as_dict(),
        "replies": replies.as_dict(),
        "commands": commands.as_dict(),
        "detail": detail,
        "summary": (
            f"{len(replies.replies)} new repl{'y' if len(replies.replies) == 1 else 'ies'}, "
            f"{len(bounces.permanent)} newly bounced, "
            f"{len(replies.opt_outs)} opted out"
        ),
    }
