"""Whether a domain can receive mail, asked before we try to send to it.

Addresses in this corpus were validated for syntax and for a plausible TLD, and
nothing checked the one thing that decides whether a message can arrive. A dead
domain was found out by bouncing, which is the worst way to learn it: the bounce
is the part that costs sender reputation, and enough of them in an hour pauses
the campaign.

**MX, and deliberately nothing else.** No SMTP ``RCPT TO`` probe. Opening a
connection to a stranger's mail server to ask whether a mailbox exists is a good
way to get an address listed, and the whole reason this module exists is to
protect the account.

**The failure direction is the design.** A first attempt at this used an
A-record lookup and pronounced `poulinagroup.com` and `banquezitouna.com` dead.
Both are real Tunisian companies with MX records and no apex A record, which is
ordinary; that check would have silently dropped them. So: only a definite "this
domain has no MX" counts as undeliverable. A timeout, a SERVFAIL, a missing
resolver - every one of those is *unknown*, and unknown always sends.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import dns.exception
import dns.resolver
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import DomainCheck, QueueEntry, QueueState, Recipient
from app.logging import get_logger

log = get_logger(__name__)

#: How long an answer is trusted before it is asked again.
#:
#: A live domain rarely stops being live, so a week is plenty and keeps the
#: recurring sweep to a trickle. A dead one is re-checked daily because that is
#: the answer most likely to be wrong in the direction that costs something - a
#: company fixing its DNS, or a registration completing. An unknown is retried
#: within the hour, since it usually means the failure was ours.
FRESH_FOR = {
    True: timedelta(days=7),
    False: timedelta(days=1),
    None: timedelta(hours=1),
}

#: Per lookup. Short on purpose: a sweep of four thousand domains cannot wait
#: fifteen seconds on each straggler, and a slow answer is an unknown, which
#: sends anyway.
LOOKUP_TIMEOUT = 5.0


@dataclass(slots=True)
class SweepReport:
    checked: int = 0
    live: int = 0
    dead: int = 0
    unknown: int = 0
    skipped_entries: int = 0
    total_domains: int = 0

    def summary(self) -> str:
        if not self.checked:
            return f"Domain check: nothing stale, {self.total_domains} domains known"
        parts = [f"{self.checked} domain(s) checked"]
        if self.dead:
            parts.append(f"{self.dead} cannot receive mail")
        if self.unknown:
            parts.append(f"{self.unknown} unknown")
        if self.skipped_entries:
            parts.append(f"{self.skipped_entries} queued send(s) skipped")
        return "Domain check: " + ", ".join(parts)


def _resolver() -> dns.resolver.Resolver:
    resolver = dns.resolver.Resolver()
    resolver.timeout = LOOKUP_TIMEOUT
    resolver.lifetime = LOOKUP_TIMEOUT
    return resolver


def lookup_mx(
    domain: str, resolver: dns.resolver.Resolver | None = None
) -> tuple[bool | None, str]:
    """``(has_mx, why)``. ``None`` means the question was not answered.

    ``NoAnswer`` and ``NXDOMAIN`` are the only two results that mean "no", and
    they mean different things worth keeping apart in the reason: one is a domain
    that exists but accepts no mail, the other is a domain that does not exist.
    Everything else - timeout, SERVFAIL, no nameserver reachable - is unknown.
    """
    resolver = resolver or _resolver()
    try:
        answers = resolver.resolve(domain, "MX")
    except dns.resolver.NXDOMAIN:
        return False, "domain does not exist"
    except dns.resolver.NoAnswer:
        return False, "domain exists but publishes no MX record"
    except dns.exception.DNSException as exc:
        # Timeout, SERVFAIL, no resolver configured. Not an answer, and being
        # treated as one is how a DNS blip would stop a campaign.
        return None, f"{type(exc).__name__}: {exc}"[:255]
    return bool(len(answers)), ""


def stale_domains(session: Session, limit: int | None = None) -> list[str]:
    """Domains whose answer is missing or old enough to ask again.

    Every distinct recipient domain, minus the ones checked recently enough for
    their last answer. Without this the recurring sweep would re-ask four
    thousand domains every three hours - thirty-four thousand queries a day for
    something that barely changes.
    """
    now = datetime.now()
    known = {
        row.domain: row
        for row in session.execute(select(DomainCheck)).scalars()
    }
    domains = [
        d for (d,) in session.execute(
            select(Recipient.domain).where(Recipient.domain != "").distinct()
        ).all()
    ]

    due = []
    for domain in domains:
        row = known.get(domain)
        if row is None:
            due.append(domain)
            continue
        if now - row.checked_at >= FRESH_FOR[row.has_mx]:
            due.append(domain)
    due.sort()
    return due[:limit] if limit else due


def sweep(session: Session, limit: int | None = None) -> SweepReport:
    """Check the stale domains, record the answers, and settle what cannot be sent.

    Runs on a schedule and on demand. The first pass over a fresh corpus is the
    long one - four thousand domains - and every pass after it is a trickle,
    because `stale_domains` only returns what is worth asking again.

    Queued sends to a domain that turns out to be dead are settled here rather
    than being left for the worker to discover one at a time: they are certain
    bounces, and each one costs sender reputation on the way to teaching us
    nothing we do not already know.
    """
    from concurrent.futures import ThreadPoolExecutor

    report = SweepReport()
    report.total_domains = int(
        session.execute(
            select(func.count(func.distinct(Recipient.domain))).where(Recipient.domain != "")
        ).scalar_one()
    )
    due = stale_domains(session, limit=limit)
    if not due:
        return report

    resolver = _resolver()

    def check(domain: str) -> tuple[str, bool | None, str]:
        has_mx, why = lookup_mx(domain, resolver)
        return domain, has_mx, why

    # Concurrent because four thousand sequential lookups at up to five seconds
    # each is hours. Bounded because a resolver answering thousands of parallel
    # queries starts refusing them, and a refusal reads as unknown.
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(check, due))

    existing = {
        row.domain: row
        for row in session.execute(
            select(DomainCheck).where(DomainCheck.domain.in_(due))
        ).scalars()
    }
    now = datetime.now()
    dead: list[str] = []
    for domain, has_mx, why in results:
        row = existing.get(domain)
        if row is None:
            row = DomainCheck(domain=domain)
            session.add(row)
        row.has_mx = has_mx
        row.checked_at = now
        row.error = why
        report.checked += 1
        if has_mx is True:
            report.live += 1
        elif has_mx is False:
            report.dead += 1
            dead.append(domain)
        else:
            report.unknown += 1
    session.flush()

    if dead:
        report.skipped_entries = _skip_queued(session, dead)
    session.flush()
    log.info(
        "domains.swept",
        checked=report.checked,
        dead=report.dead,
        unknown=report.unknown,
        skipped=report.skipped_entries,
    )
    return report


def _skip_queued(session: Session, dead: list[str]) -> int:
    """Settle pending sends to domains that cannot receive mail.

    ``SKIPPED``, not blocked, and the recipient's own status is left alone. A
    blacklisted address is a decision somebody made; a domain with no MX is a
    fact that can change, and this has to reverse itself when it does.
    """
    entries = list(
        session.execute(
            select(QueueEntry)
            .join(Recipient, Recipient.id == QueueEntry.recipient_id)
            .where(
                QueueEntry.state == QueueState.PENDING.value,
                Recipient.domain.in_(dead),
            )
        ).scalars()
    )
    for entry in entries:
        entry.state = QueueState.SKIPPED.value
        entry.note = "domain cannot receive mail (no MX record)"
    return len(entries)
