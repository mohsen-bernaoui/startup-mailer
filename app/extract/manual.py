"""Addresses added by hand, rather than scraped out of the corpus.

Until now an address could only enter the database one way: drop a file into the
server's input folder and re-scan the whole corpus. There was no way to say "also
write to this person", and the campaign wizard's individual pick refuses an
address it cannot already find.

Nothing here re-implements extraction. Typed text goes through the same matcher
the corpus does, an uploaded file goes through the same readers, and both end at
the same :func:`~app.extract.ingest.ingest` - which is what makes a hand-added
address inherit every protection the scraped ones have: an address already
contacted keeps its status, a hand-triaged one is not overwritten by a fresh
guess, and anything on the blacklist is blocked on the way in.
"""

from __future__ import annotations

import hashlib
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Recipient
from app.extract.build import ExtractionResult, SourceResult, raw_from_file
from app.extract.candidate import Candidate
from app.extract.ingest import IngestReport, ingest
from app.extract.matcher import find_candidates, resolve_candidate
from app.extract.readers import UnsupportedFormat
from app.extract.readers.base import supported_extensions

#: Marks a source nobody scraped.  Same device as ``LEGACY_PREFIX``, and it does
#: real work: without it an upload named ``contacts.csv`` would collide with a
#: corpus file of that name and rewrite its counts, because ``sources.filename``
#: is unique.
ADDED_PREFIX = "added:"


@dataclass(slots=True)
class AddReport:
    """What one add did, per address.

    Per address rather than as totals because this is the moment a mistake is
    fixable: a typo reported as "1 not added" is a puzzle, and the same typo
    reported next to the text that produced it is a correction.
    """

    source: str
    added: list[Candidate] = field(default_factory=list)
    #: Could not be resolved to a valid address - a typo, or a run the repair
    #: rules could not split. Reported rather than stored: queueing one is a
    #: certain bounce, and bounces are what this product spends its care on.
    rejected: list[Candidate] = field(default_factory=list)
    ingested: IngestReport = field(default_factory=IngestReport)

    @property
    def found(self) -> int:
        return len(self.added) + len(self.rejected)

    def as_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "found": self.found,
            "added": [c.email for c in self.added],
            "rejected": [
                {"raw": c.raw, "guess": c.email, "reason": c.reason or "not a valid address"}
                for c in self.rejected
            ],
            **self.ingested.as_dict(),
        }


def known_domains(session: Session) -> frozenset[str]:
    """Every domain already in the database, as evidence for the repair rules.

    Corpus extraction learns its domains from the files being read.  A single
    typed address has no such evidence, so it borrows the four thousand domains
    already collected - which is what lets ``repair_local`` unglue a run like
    ``gmail.comreda.maaroufi`` on the way in.
    """
    return frozenset(
        session.execute(select(Recipient.domain).distinct()).scalars()
    )


def from_text(text: str, domains: frozenset[str], *, label: str = "") -> SourceResult:
    """Addresses in a typed or pasted block.

    One address, twenty separated by commas, or a block of prose with addresses
    buried in it all take the same path: the matcher already handles every one
    of those, and a hand-rolled split on commas would handle fewer.
    """
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    # The timestamp is for reading and the digest is for identity. A timestamp
    # alone is only unique to the second, so two batches typed in quick
    # succession became one source row - the second overwriting the first's
    # counts, and both campaigns' worth of addresses filed under one name.
    # Pasting the *same* text twice still lands on one source, which is right:
    # it is the same batch, added again.
    name = label or f"{datetime.now(UTC):typed %Y-%m-%d %H:%M} ({digest[:6]})"
    return SourceResult(
        name=f"{ADDED_PREFIX}{name}",
        sha256=digest,
        kind="typed",
        candidates=find_candidates(text, domains),
    )


def from_upload(filename: str, data: bytes, domains: frozenset[str]) -> SourceResult:
    """Addresses in an uploaded file, read the way a corpus file is read.

    Every format the corpus supports, not only the two obvious ones - the
    readers are already registered, so ``.xlsx`` and ``.pdf`` cost nothing extra
    and refusing them would be an arbitrary rule to explain.

    Written to a temp file because the readers take a path: ``xlrd`` and
    ``pypdf`` both seek, so a stream would not do.
    """
    suffix = Path(filename).suffix.lower()
    if suffix not in supported_extensions():
        raise UnsupportedFormat(
            f"no reader for {suffix or 'a file with no extension'!r}. "
            f"Supported: {', '.join(sorted(supported_extensions()))}"
        )

    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as handle:
        handle.write(data)
        path = Path(handle.name)
    try:
        raw = raw_from_file(path)
    finally:
        path.unlink(missing_ok=True)

    return SourceResult(
        name=f"{ADDED_PREFIX}{Path(filename).name}",
        sha256=hashlib.sha256(data).hexdigest(),
        kind=suffix.lstrip("."),
        candidates=[resolve_candidate(item, domains) for item in sorted(raw)],
    )


def _one_per_address(candidates: list[Candidate]) -> list[Candidate]:
    """Collapse candidates that resolve to the same address.

    A candidate is produced per *raw* string, so ``rh@a.tn, RH@A.TN`` is two of
    them - and pasting a list that repeats an address is ordinary. ``ingest``
    would write one row either way, but the report is what you read, and "2
    addresses added" for one address is the report lying.

    A sendable duplicate wins over a rejected one: two spellings of the same
    address where one resolves cleanly means the address is fine.
    """
    best: dict[str, Candidate] = {}
    for candidate in candidates:
        current = best.get(candidate.email)
        if current is None or (candidate.sendable and not current.sendable):
            best[candidate.email] = candidate
    return list(best.values())


def add(session: Session, found: SourceResult) -> AddReport:
    """Store the sendable candidates, and report the rest rather than dropping them.

    ``Candidate.sendable`` is the split - ``CLEAN`` or ``REPAIRED`` - which is
    the same line extraction already draws. A ``SUSPECT`` candidate is one the
    matcher could not resolve into a valid address at all, so it is handed back
    with the text that produced it instead of being written down as though it
    were a real address.
    """
    report = AddReport(source=found.name)
    for candidate in _one_per_address(found.candidates):
        (report.added if candidate.sendable else report.rejected).append(candidate)

    if not report.added:
        return report

    # Only the sendable ones reach `ingest`, so nothing rejected here can end up
    # sitting in the triage queue as though somebody had scraped it.
    sendable = SourceResult(
        name=found.name, sha256=found.sha256, kind=found.kind, candidates=report.added
    )
    report.ingested = ingest(
        session,
        ExtractionResult(
            sources={sendable.name: sendable},
            generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
        ),
        event_kind="addresses.added",
        event_message=(
            f"{len(report.added)} address(es) added by hand as {found.name}"
            + (f", {len(report.rejected)} not usable" if report.rejected else "")
        ),
    )
    return report
