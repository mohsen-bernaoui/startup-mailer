"""Load an extraction result into the database.

Re-running extraction is safe and expected - new files get dropped into the
corpus, and the repair rules improve.  So this is an upsert that protects
everything the send history knows:

* an address already sent, bounced, replied or blocked keeps that status;
* a hand-corrected triage decision is never overwritten by a fresh guess;
* an address that disappears from its source file is kept, not deleted, because
  the sent-log points at it.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.blocklist import apply_all
from app.db.models import Recipient, RecipientSource, RecipientStatus, Source
from app.db.repositories import record_event
from app.extract.build import ExtractionResult

#: Statuses that reflect real-world contact, and therefore outrank re-extraction.
PROTECTED_STATUSES = frozenset(
    {
        RecipientStatus.SENT.value,
        RecipientStatus.BOUNCED.value,
        RecipientStatus.REPLIED.value,
        RecipientStatus.BLOCKED.value,
    }
)


@dataclass(slots=True)
class IngestReport:
    sources: int = 0
    created: int = 0
    updated: int = 0
    protected: int = 0
    unchanged: int = 0
    blocked: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "sources": self.sources,
            "created": self.created,
            "updated": self.updated,
            "protected": self.protected,
            "unchanged": self.unchanged,
            "blocked": self.blocked,
        }


def ingest(
    session: Session,
    result: ExtractionResult,
    *,
    event_kind: str = "extract.completed",
    event_message: str = "",
) -> IngestReport:
    """Upsert every candidate in ``result``.

    ``event_kind`` and ``event_message`` exist because this is no longer only
    reached by re-scanning the corpus. Addresses added by hand come through here
    to inherit every protection below, and logging two typed addresses as
    "Extraction: 1 clean, 0 repaired across 1 sources" describes something that
    did not happen.
    """
    report = IngestReport()

    existing_sources = {
        source.filename: source
        for source in session.execute(select(Source)).scalars()
    }
    existing_recipients = {
        recipient.email: recipient
        for recipient in session.execute(select(Recipient)).scalars()
    }
    # Membership already recorded, so re-running extraction does not try to
    # insert a row that is already there.
    existing_links: set[tuple[int, int]] = set(
        session.execute(
            select(RecipientSource.recipient_id, RecipientSource.source_id)
        ).tuples()
    )

    for name, source_result in result.sources.items():
        source = existing_sources.get(name)
        if source is None:
            source = Source(filename=name, sha256=source_result.sha256, kind=source_result.kind)
            session.add(source)
            existing_sources[name] = source
        source.sha256 = source_result.sha256
        source.kind = source_result.kind
        source.duplicate_of = source_result.duplicate_of
        source.counts = source_result.counts
        report.sources += 1
        session.flush()

        for candidate in source_result.candidates:
            if not candidate.email or "@" not in candidate.email:
                continue
            recipient = existing_recipients.get(candidate.email)

            if recipient is None:
                recipient = Recipient(
                    email=candidate.email,
                    source_id=source.id,
                    domain=candidate.domain,
                    local_part=candidate.local_part[:64],
                    quality=candidate.quality.value,
                    status=RecipientStatus.NEW.value,
                    raw=candidate.raw,
                    repair_rule=candidate.rule[:255],
                    suspect_reason=candidate.reason[:64],
                )
                session.add(recipient)
                session.flush()
                existing_recipients[candidate.email] = recipient
                _link(session, existing_links, recipient, source, candidate.quality.value)
                report.created += 1
                continue

            # Membership is recorded for every file the address appears in, not
            # just the first.  51% of this corpus appears in more than one, and
            # first-wins attribution made "select this whole file" quietly return
            # a subset of it.
            _link(session, existing_links, recipient, source, candidate.quality.value)

            if recipient.status in PROTECTED_STATUSES:
                report.protected += 1
                continue
            if recipient.triage_note:
                # A human already ruled on this address; a fresh guess does not
                # get to overrule them.
                report.protected += 1
                continue

            changed = False
            if recipient.quality != candidate.quality.value:
                recipient.quality = candidate.quality.value
                changed = True
            if recipient.source_id is None:
                recipient.source_id = source.id
                changed = True
            if recipient.repair_rule != candidate.rule[:255]:
                recipient.repair_rule = candidate.rule[:255]
                changed = True
            if recipient.suspect_reason != candidate.reason[:64]:
                recipient.suspect_reason = candidate.reason[:64]
                changed = True

            report.updated += changed
            report.unchanged += not changed

    # Anything matching the blacklist is blocked on the way in, so re-running
    # extraction never resurrects an address you excluded.
    report.blocked = apply_all(session)

    stats = result.stats
    record_event(
        session,
        event_kind,
        event_message
        or (
            f"Extraction: {stats['clean']} clean, {stats['repaired']} repaired, "
            f"{stats['suspect']} suspect across {stats['sources']} sources "
            f"({report.created} new addresses)"
        ),
        payload={**stats, **report.as_dict()},
    )
    session.flush()
    return report


def _link(
    session: Session,
    existing: set[tuple[int, int]],
    recipient: Recipient,
    source: Source,
    quality: str,
) -> None:
    key = (recipient.id, source.id)
    if key in existing:
        return
    session.add(
        RecipientSource(recipient_id=recipient.id, source_id=source.id, quality=quality)
    )
    existing.add(key)


