"""Human decisions about addresses the extractor could not resolve.

Lives here rather than in the route handler because ``app/api/__init__.py``
states the rule the rest of the codebase follows: *route handlers stay thin, the
logic lives in app.campaigns, app.sending and app.extract so the CLI behaves
identically*. This was the one place that broke it, and the consequence was
exactly what the rule exists to prevent - triage was reachable only over HTTP,
so the safety guard below could not be exercised from the command line at all.

The guard is the reason this is worth being careful about. A dropped address and
a blacklisted one both sit at ``BLOCKED``, so undoing a triage decision must
never quietly undo the two decisions that are not triage's to reverse: an
explicit blacklist entry, and someone replying to ask not to be contacted.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import blocklist
from app.db.models import Recipient, RecipientStatus
from app.db.repositories import record_event
from app.extract.tlds import is_tld

Decision = Literal["approve", "reject", "fix", "restore"]


class TriageError(RuntimeError):
    """A decision that cannot be applied.  Carries an HTTP-ish reason code so
    the route can map it without re-deriving why."""

    def __init__(self, message: str, *, conflict: bool = False) -> None:
        super().__init__(message)
        self.conflict = conflict


@dataclass(slots=True)
class Result:
    id: int
    email: str
    quality: str
    status: str
    triage_decision: str
    warning: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "email": self.email,
            "quality": self.quality,
            "status": self.status,
            "triage_decision": self.triage_decision,
            "warning": self.warning,
        }


def blocked_by_triage_only(session: Session, recipient: Recipient) -> str:
    """``""`` when a triage decision may lift this block, else the reason it may not.

    Restoring an opt-out would mail a person who explicitly said no, which is
    the single worst thing this application could do.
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


def undeliverable_warning(email: str) -> str:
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


def decide(
    session: Session,
    recipient: Recipient,
    decision: Decision,
    *,
    corrected_email: str = "",
    note: str = "",
) -> Result:
    """Apply one decision.  Raises :class:`TriageError` if it cannot be applied.

    The decision sticks: :mod:`app.extract.ingest` will not overwrite an address
    that carries a triage note, so re-running extraction never re-asks.
    """
    warning = ""

    if decision == "approve":
        recipient.quality = "clean"
        recipient.suspect_reason = ""
        recipient.triage_note = note or "approved manually"
        recipient.triage_decision = "kept"

    elif decision == "reject":
        recipient.status = RecipientStatus.BLOCKED.value
        recipient.triage_note = note or "rejected in triage"
        recipient.triage_decision = "dropped"

    elif decision == "restore":
        # Putting back something dropped by mistake. Previously impossible: the
        # address left the only screen that listed it and there was no way back.
        refusal = blocked_by_triage_only(session, recipient)
        if refusal:
            raise TriageError(refusal, conflict=True)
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
        corrected = corrected_email.strip().lower()
        if "@" not in corrected or corrected.startswith("@") or corrected.endswith("@"):
            raise TriageError(
                "a corrected address needs a local part and a domain, like rh@company.tn"
            )
        clash = (
            session.execute(select(Recipient).where(Recipient.email == corrected))
            .scalars()
            .first()
        )
        if clash is not None and clash.id != recipient.id:
            raise TriageError(
                f"{corrected} already exists as recipient {clash.id}", conflict=True
            )
        # Correcting an address you had dropped is a change of mind about the
        # drop, so it comes back into the list - but only if the block came from
        # triage, never if it came from the blacklist or an opt-out. Without this
        # the fix path would be the way around the restore guard.
        if recipient.status == RecipientStatus.BLOCKED.value:
            refusal = blocked_by_triage_only(session, recipient)
            if refusal:
                raise TriageError(refusal, conflict=True)
            recipient.status = RecipientStatus.NEW.value
        recipient.email = corrected
        recipient.local_part, recipient.domain = corrected.split("@", 1)
        recipient.quality = "clean"
        recipient.suspect_reason = ""
        recipient.triage_note = note or "corrected manually"
        recipient.triage_decision = "fixed"
        warning = undeliverable_warning(corrected)

    session.flush()
    return Result(
        id=recipient.id,
        email=recipient.email,
        quality=recipient.quality,
        status=recipient.status,
        triage_decision=recipient.triage_decision,
        warning=warning,
    )
