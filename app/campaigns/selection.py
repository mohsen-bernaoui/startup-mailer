"""Turn a campaign's stored selection intent into a concrete set of recipients.

A selection is a list of operations, not a list of addresses:

    include_source  "Start Up mails/american companies.xls"
    include_filter  {quality: [clean], local_part: "rh"}
    include_one     rh@acmetel.com.tn
    exclude_one     info@sampleisp.tn

Includes union, excludes subtract, and unreachable addresses are dropped last so
that "the whole file" never quietly means "including the 61 people you already
wrote to".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Campaign, Recipient, RecipientSource, SelectionMode, Source
from app.db.repositories import UNREACHABLE, RecipientFilter, recipient_query


@dataclass(slots=True)
class SelectionSummary:
    """What the current selection adds up to, for the live count in the UI."""

    selected: int = 0
    excluded: int = 0
    already_contacted: int = 0
    suspect_skipped: int = 0
    per_domain_trimmed: int = 0
    sources: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "selected": self.selected,
            "excluded": self.excluded,
            "already_contacted": self.already_contacted,
            "suspect_skipped": self.suspect_skipped,
            "per_domain_trimmed": self.per_domain_trimmed,
            "sources": self.sources,
        }


def _ids_for_source(session: Session, filename: str) -> set[int]:
    """Every address that appears in this file, whatever its quality.

    Joined through ``recipient_sources`` rather than ``Recipient.source_id``:
    51% of this corpus's addresses appear in more than one file, and first-wins
    attribution meant selecting the whole of ``STARTUPSTECH.pdf`` returned 88 of
    its 103 addresses.

    Suspects are returned and dropped by the caller rather than filtered out
    here, so the summary can say how many were skipped - excluding them in the
    query left that counter permanently at zero.
    """
    stmt = (
        select(Recipient.id)
        .join(RecipientSource, RecipientSource.recipient_id == Recipient.id)
        .join(Source, RecipientSource.source_id == Source.id)
        .where(Source.filename == filename)
    )
    return set(session.execute(stmt).scalars())


def _ids_for_filter(session: Session, payload: dict[str, Any]) -> set[int]:
    filters = RecipientFilter.from_payload(payload)
    stmt = recipient_query(filters).order_by(None).with_only_columns(Recipient.id)
    return set(session.execute(stmt).scalars())


def _id_for_email(session: Session, email: str) -> int | None:
    stmt = select(Recipient.id).where(Recipient.email == email.strip().lower())
    return session.execute(stmt).scalars().first()


def resolve_selection(
    session: Session,
    campaign: Campaign,
    *,
    include_suspect: bool = False,
    per_domain_cap: int | None = None,
    one_per_domain: bool = False,
) -> tuple[list[Recipient], SelectionSummary]:
    """Apply every stored operation and return the recipients, in send order."""
    summary = SelectionSummary()
    included: set[int] = set()
    excluded: set[int] = set()

    for selection in campaign.selections:
        mode = selection.mode
        payload = selection.payload or {}

        if mode == SelectionMode.INCLUDE_SOURCE.value:
            filename = str(payload.get("source", ""))
            summary.sources.append(filename)
            included |= _ids_for_source(session, filename)
        elif mode == SelectionMode.INCLUDE_FILTER.value:
            included |= _ids_for_filter(session, payload)
        elif mode == SelectionMode.INCLUDE_ONE.value:
            found = _id_for_email(session, str(payload.get("email", "")))
            if found is not None:
                included.add(found)
        elif mode == SelectionMode.EXCLUDE_ONE.value:
            found = _id_for_email(session, str(payload.get("email", "")))
            if found is not None:
                excluded.add(found)

    summary.excluded = len(included & excluded)
    candidate_ids = included - excluded
    if not candidate_ids:
        return [], summary

    recipients = list(
        session.execute(
            select(Recipient).where(Recipient.id.in_(candidate_ids)).order_by(Recipient.email)
        ).scalars()
    )

    kept: list[Recipient] = []
    for recipient in recipients:
        if recipient.status in UNREACHABLE:
            summary.already_contacted += 1
            continue
        if recipient.quality == "suspect" and not include_suspect:
            summary.suspect_skipped += 1
            continue
        kept.append(recipient)

    if one_per_domain:
        kept, trimmed = _one_per_domain(kept)
        summary.per_domain_trimmed += trimmed
    elif per_domain_cap:
        kept, trimmed = _cap_per_domain(kept, per_domain_cap)
        summary.per_domain_trimmed += trimmed

    summary.selected = len(kept)
    return kept, summary


#: Role addresses reach the people who actually read applications, and are
#: preferred over a named individual when only one address per company is wanted.
ROLE_PREFERENCE = (
    "rh",
    "recrutement",
    "recruitment",
    "jobs",
    "job",
    "careers",
    "career",
    "hr",
    "emploi",
    "stage",
    "contact",
    "info",
)


def _role_rank(recipient: Recipient) -> int:
    local = recipient.local_part.lower()
    for index, role in enumerate(ROLE_PREFERENCE):
        if local == role or local.startswith(f"{role}.") or local.startswith(f"{role}-"):
            return index
    return len(ROLE_PREFERENCE)


def _one_per_domain(recipients: list[Recipient]) -> tuple[list[Recipient], int]:
    best: dict[str, Recipient] = {}
    for recipient in recipients:
        current = best.get(recipient.domain)
        if current is None or _role_rank(recipient) < _role_rank(current):
            best[recipient.domain] = recipient
    kept = sorted(best.values(), key=lambda r: r.email)
    return kept, len(recipients) - len(kept)


def _cap_per_domain(recipients: list[Recipient], cap: int) -> tuple[list[Recipient], int]:
    """Keep at most ``cap`` addresses per company, best roles first, so one
    company does not receive eight near-identical applications."""
    by_domain: dict[str, list[Recipient]] = {}
    for recipient in recipients:
        by_domain.setdefault(recipient.domain, []).append(recipient)

    kept: list[Recipient] = []
    for group in by_domain.values():
        group.sort(key=lambda r: (_role_rank(r), r.email))
        kept.extend(group[:cap])
    kept.sort(key=lambda r: r.email)
    return kept, len(recipients) - len(kept)


def summarise_selection(
    session: Session, campaign: Campaign, **kwargs: object
) -> SelectionSummary:
    _, summary = resolve_selection(session, campaign, **kwargs)  # type: ignore[arg-type]
    return summary
