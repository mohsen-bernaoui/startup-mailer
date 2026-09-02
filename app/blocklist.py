"""The blacklist: addresses and domains that must never be contacted.

One mechanism, enforced at three points, because the previous split - a
recipient status honoured at selection and a text file honoured only at send -
made blacklisting invisible until the moment it silently took effect.

    selection   matching recipients carry ``BLOCKED``, which
                ``resolve_selection`` already excludes, so a blacklisted address
                is greyed out in the table and subtracted from the count *before*
                you approve anything.
    ingest      new addresses matching a pattern are blocked on import, so
                re-running extraction never resurrects someone you excluded.
    send        the worker checks again, catching anything blacklisted after the
                queue was built.

``data/suppression.txt`` is imported here on boot and whenever it changes, so
editing it by hand keeps working and remains the fastest way to paste a batch.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import BlocklistEntry, Recipient, RecipientStatus
from app.db.repositories import record_event
from app.logging import get_logger

log = get_logger(__name__)

EMAIL = "email"
DOMAIN = "domain"

MANUAL = "manual"
OPTOUT = "optout"
BOUNCE = "bounce"
IMPORTED = "imported"


@dataclass(frozen=True, slots=True)
class Match:
    pattern: str
    kind: str
    reason: str

    def describe(self) -> str:
        label = "domain" if self.kind == DOMAIN else "address"
        return f"blacklisted {label} {self.pattern}" + (f" ({self.reason})" if self.reason else "")


def normalise(pattern: str) -> tuple[str, str]:
    """``(pattern, kind)``.

    ``@competitor.com`` and ``competitor.com`` both mean the whole domain;
    anything containing an ``@`` with a local part is a single address.
    """
    entry = pattern.strip().lower().lstrip("@")
    if not entry:
        raise ValueError("empty blacklist pattern")
    if "@" in entry:
        return entry, EMAIL
    return entry, DOMAIN


def matches(pattern: str, kind: str, email: str) -> bool:
    email = email.strip().lower()
    if kind == EMAIL:
        return email == pattern
    domain = email.split("@")[-1]
    # A domain entry covers its subdomains too: blocking competitor.com should
    # not leave mail.competitor.com reachable.
    return domain == pattern or domain.endswith(f".{pattern}")


def entries(session: Session) -> list[BlocklistEntry]:
    return list(
        session.execute(select(BlocklistEntry).order_by(BlocklistEntry.pattern)).scalars()
    )


def find(session: Session, email: str) -> Match | None:
    """The entry blocking ``email``, or ``None``.

    Queried per send rather than cached: one indexed lookup every ninety seconds
    costs nothing, and a cache is one more thing that can be stale at exactly the
    wrong moment.
    """
    email = email.strip().lower()
    candidates = session.execute(
        select(BlocklistEntry).where(
            (BlocklistEntry.pattern == email) | (BlocklistEntry.kind == DOMAIN)
        )
    ).scalars()
    for entry in candidates:
        if matches(entry.pattern, entry.kind, email):
            return Match(entry.pattern, entry.kind, entry.reason)
    return None


def add(
    session: Session,
    pattern: str,
    *,
    reason: str = "",
    source: str = MANUAL,
) -> tuple[BlocklistEntry, int]:
    """Blacklist a pattern and block everything it matches.

    Returns ``(entry, recipients_blocked)``.
    """
    normalised, kind = normalise(pattern)
    entry = (
        session.execute(select(BlocklistEntry).where(BlocklistEntry.pattern == normalised))
        .scalars()
        .first()
    )
    if entry is None:
        entry = BlocklistEntry(
            pattern=normalised, kind=kind, reason=reason[:255], source=source
        )
        session.add(entry)
        session.flush()
    elif reason and not entry.reason:
        entry.reason = reason[:255]

    blocked = _apply_entry(session, entry)
    record_event(
        session,
        "blocklist.added",
        f"Blacklisted {normalised} ({blocked} recipient(s) blocked)"
        + (f" - {reason}" if reason else ""),
        payload={"pattern": normalised, "kind": kind, "source": source, "blocked": blocked},
    )
    session.flush()
    return entry, blocked


def remove(session: Session, pattern: str) -> int:
    """Un-blacklist a pattern and release recipients it alone was blocking.

    A recipient blocked by another entry, or blocked for an unrelated reason,
    stays blocked - releasing them would silently undo a second decision.
    """
    normalised, _ = normalise(pattern)
    entry = (
        session.execute(select(BlocklistEntry).where(BlocklistEntry.pattern == normalised))
        .scalars()
        .first()
    )
    if entry is None:
        return 0

    session.delete(entry)
    session.flush()

    released = 0
    blocked_recipients = session.execute(
        select(Recipient).where(Recipient.status == RecipientStatus.BLOCKED.value)
    ).scalars()
    for recipient in blocked_recipients:
        if find(session, recipient.email) is not None:
            continue
        if recipient.optout_phrase:
            # They asked to be left alone; the blacklist entry was incidental.
            continue
        recipient.status = RecipientStatus.NEW.value
        released += 1

    record_event(
        session,
        "blocklist.removed",
        f"Removed {normalised} from the blacklist ({released} recipient(s) released)",
        payload={"pattern": normalised, "released": released},
    )
    session.flush()
    return released


def _apply_entry(session: Session, entry: BlocklistEntry) -> int:
    """Mark every recipient this entry matches as blocked."""
    if entry.kind == EMAIL:
        candidates = session.execute(
            select(Recipient).where(Recipient.email == entry.pattern)
        ).scalars()
    else:
        candidates = session.execute(
            select(Recipient).where(
                (Recipient.domain == entry.pattern)
                | (Recipient.domain.endswith(f".{entry.pattern}"))
            )
        ).scalars()

    blocked = 0
    for recipient in candidates:
        if recipient.status == RecipientStatus.BLOCKED.value:
            continue
        recipient.status = RecipientStatus.BLOCKED.value
        blocked += 1
    session.flush()
    return blocked


def apply_all(session: Session) -> int:
    """Re-apply every entry.  Run after an import and after extraction."""
    total = 0
    for entry in entries(session):
        total += _apply_entry(session, entry)
    return total


def import_file(session: Session, path: Path) -> int:
    """Import ``data/suppression.txt``, so hand-editing keeps working.

    Idempotent: existing patterns are left alone rather than duplicated.
    """
    if not path.is_file():
        return 0
    added = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        # Strip a trailing comment before the pattern is read.
        #
        # `export_file` writes the reason inline as "pattern  # reason", and this
        # only skipped lines that *begin* with a hash, so a whole exported line
        # was imported as the pattern. Every export/import cycle then produced
        # another entry one comment longer than the last:
        #
        #   contact@x.io
        #   contact@x.io  # already emailed
        #   contact@x.io  # already emailed  # from suppression.txt
        #
        # Neither an address nor a domain can contain a hash, so splitting on it
        # is unambiguous.
        raw = line.split("#", 1)[0].strip()
        if not raw:
            continue
        try:
            normalised, _ = normalise(raw)
        except ValueError:
            continue
        exists = (
            session.execute(select(BlocklistEntry).where(BlocklistEntry.pattern == normalised))
            .scalars()
            .first()
        )
        if exists is not None:
            continue
        add(session, normalised, reason="from suppression.txt", source=IMPORTED)
        added += 1
    if added:
        log.info("blocklist.imported", path=str(path), added=added)
    return added


def export_file(session: Session, path: Path) -> int:
    """Write the table back out, so the file and the table never drift apart."""
    lines = [
        "# Addresses and domains that must never be contacted.",
        "# Managed from the Blacklist tab; edit here for bulk changes.",
        "# A bare domain blocks that domain and its subdomains.",
        "#",
    ]
    rows = entries(session)
    for entry in rows:
        note = f"  # {entry.reason}" if entry.reason else ""
        lines.append(f"{entry.pattern}{note}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(rows)


def block_recipient(
    session: Session, recipient: Recipient, *, reason: str, source: str = MANUAL
) -> None:
    """Blacklist one recipient by address, recording why."""
    recipient.status = RecipientStatus.BLOCKED.value
    if reason and not recipient.optout_phrase and source == OPTOUT:
        recipient.optout_phrase = reason[:255]
    add(session, recipient.email, reason=reason, source=source)


def blocked_count(session: Session) -> int:
    return int(
        session.execute(
            select(func.count(Recipient.id)).where(
                Recipient.status == RecipientStatus.BLOCKED.value
            )
        ).scalar_one()
    )
