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

from sqlalchemy import case, select
from sqlalchemy.orm import Session

from app.db.models import (
    Campaign,
    DomainCheck,
    Recipient,
    RecipientSource,
    RecipientStatus,
    SelectionMode,
    Source,
)
from app.db.repositories import UNREACHABLE, RecipientFilter, recipient_query
from app.extract.tlds import is_consumer_domain
from app.settings import get_settings


@dataclass(slots=True)
class SelectionSummary:
    """What the current selection adds up to, for the live count in the UI."""

    selected: int = 0
    excluded: int = 0
    already_contacted: int = 0
    suspect_skipped: int = 0
    blacklisted: int = 0
    #: Your own address, found in the scraped list.  It is in there: the corpus
    #: was scraped from public directories and one of them lists you.
    own_address: int = 0
    #: ``noreply@``, ``postmaster@``, ``abuse@`` and the rest - addresses that
    #: reach a robot or nobody.
    role_address: int = 0
    #: Suspects included because you reviewed them and chose them by name.
    suspect_chosen: int = 0
    #: Domains that publish no MX record, so nothing sent there can arrive.
    #: Its own count rather than folded into `excluded`: this is not a decision
    #: anybody made, and it reverses itself when a domain fixes its DNS.
    undeliverable: int = 0
    #: Addresses held back because their *kind* has earned a bad reputation -
    #: see `stopped_kinds`. Counted apart from everything else because it is the
    #: only subtraction the product makes on its own evidence, and one that
    #: silently removed a third of a queue would be indistinguishable from a bug.
    kind_stopped: int = 0
    #: Which kinds, and why, in words fit for the screen.
    stopped_kinds: list[str] = field(default_factory=list)
    per_domain_trimmed: int = 0
    #: Addresses kept despite the per-company cap because their domain is a
    #: mailbox provider, not a company.  Reported separately so the total is
    #: explainable rather than merely large.
    isp_exempt: int = 0
    sources: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "selected": self.selected,
            "excluded": self.excluded,
            "already_contacted": self.already_contacted,
            "suspect_skipped": self.suspect_skipped,
            "blacklisted": self.blacklisted,
            "own_address": self.own_address,
            "role_address": self.role_address,
            "suspect_chosen": self.suspect_chosen,
            "undeliverable": self.undeliverable,
            "kind_stopped": self.kind_stopped,
            "stopped_kinds": self.stopped_kinds,
            "per_domain_trimmed": self.per_domain_trimmed,
            "isp_exempt": self.isp_exempt,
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


#: A kind gets at least this many sends before its record is read as evidence.
#:
#: Not redundant with the confidence bound below - they refuse for different
#: reasons. This one is fairness: a category judged on a quarter of a trial has
#: not had a trial. On the numbers that prompted this, catch-alls sat at 4
#: bounces from 25, whose 95% lower bound is already 6.4% - so the bound alone
#: would have stopped them on day one, which is precisely the snap judgement the
#: measurement was built to replace.
MIN_KIND_SAMPLE = 60


def stopped_kinds(session: Session) -> dict[str, str]:
    """Kinds of address that have earned their way out of the queue.

    A kind stops being selected when we are 95% confident its true bounce rate is
    above the rate that would pause the whole campaign anyway - the *lower* bound
    of the interval, not the observed rate, so a small sample must be far worse to
    qualify and a large one need only be a little worse. The threshold is
    `HealthLimits.sustained_bounce_rate`, reused rather than tuned again, so
    there is one notion of "too high" in the product instead of two.

    It must also be worse than the other kinds taken together. When every kind is
    over the line the list is bad as a whole, not one category of it: stopping
    them all empties every queue, and with nothing sending no new evidence can
    ever lift the stop. The campaign-wide bounce guard handles that case.

    Lifetime, not windowed: this is a judgement about a category of address
    rather than about the last week, and the evidence for it should not expire
    and let a bad kind back in on a technicality.
    """
    from app.db.repositories import outcomes_by_kind
    from app.sending.policy import HealthLimits

    limits = HealthLimits()
    stopped: dict[str, str] = {}
    rows = outcomes_by_kind(session)
    for row in rows:
        if row["contacted"] < MIN_KIND_SAMPLE:
            continue
        others = [other for other in rows if other["kind"] != row["kind"]]
        contacted = sum(other["contacted"] for other in others)
        rest = sum(other["bounced"] for other in others) / contacted if contacted else 0.0
        if row["bounce_floor"] > max(limits.sustained_bounce_rate, rest):
            stopped[row["kind"]] = (
                f"{row['label']} addresses bounce at {row['bounce_rate']:.0%} "
                f"({row['bounced']}/{row['contacted']}) - at least "
                f"{row['bounce_floor']:.0%} allowing for the sample size, above the "
                f"{limits.sustained_bounce_rate:.0%} a campaign is held to"
            )
    return stopped


def resolve_selection(
    session: Session,
    campaign: Campaign,
    *,
    include_suspect: bool = False,
    per_domain_cap: int | None = None,
    one_per_domain: bool = False,
) -> tuple[list[Recipient], SelectionSummary]:
    """Apply every stored operation and return the recipients, in send order."""
    # One query rather than one per address. Only the definite "no MX" answers
    # are loaded - a domain whose lookup failed is not in here, because unknown
    # has to send.
    undeliverable = {
        d for (d,) in session.execute(
            select(DomainCheck.domain).where(DomainCheck.has_mx.is_(False))
        ).all()
    }
    # Imported here, not at module scope: `app.sending`'s package __init__ pulls
    # in the worker, which imports `app.campaigns.service`, which imports this
    # module. Deferring the one function needed breaks that cycle without moving
    # the policy away from the sender that also enforces it.
    from app.sending.policy import is_blocked_address

    settings = get_settings()
    summary = SelectionSummary()
    # Read once, not per recipient: it is a lifetime judgement about three
    # categories, and asking per address would run the query nine thousand times.
    stopped = stopped_kinds(session)
    summary.stopped_kinds = list(stopped.values())
    included: set[int] = set()
    excluded: set[int] = set()
    #: Chosen one address at a time, by name. That is a review, so it overrides
    #: the blanket "suspects are not sent" rule - and only that rule.
    picked: set[int] = set()

    for selection in campaign.selections:
        mode = selection.mode
        payload = selection.payload or {}

        if mode == SelectionMode.INCLUDE_SOURCE.value:
            filename = str(payload.get("source", ""))
            summary.sources.append(filename)
            found_ids = _ids_for_source(session, filename)
            included |= found_ids
            # A batch of addresses added by hand. Every one of them was typed or
            # chosen by name, which is the same act as picking a single address
            # and carries the same weight - so the whole source is `picked`, and
            # neither the suspect rule nor the per-company cap silently thins it.
            if payload.get("picked"):
                picked |= found_ids
        elif mode == SelectionMode.INCLUDE_FILTER.value:
            included |= _ids_for_filter(session, payload)
        elif mode == SelectionMode.INCLUDE_ONE.value:
            found = _id_for_email(session, str(payload.get("email", "")))
            if found is not None:
                included.add(found)
                picked.add(found)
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
            select(Recipient)
            .where(Recipient.id.in_(candidate_ids))
            .order_by(_send_rank(), Recipient.email)
        ).scalars()
    )

    # The two addresses the *sender* refuses were until now only checked at the
    # moment of delivery, so they were selected, counted, queued, and shown in
    # the list you approved - then skipped silently. You approved 400 and mailed
    # 398. That is the identical failure the blocklist table was created to fix
    # (see BlocklistEntry), and it survived here in a second mechanism.
    #
    # Settings are read here rather than passed in on purpose: a keyword every
    # call site has to remember is a guard that eventually gets forgotten, and
    # this one exists to keep a message off your own desk.
    own = {a.strip().lower() for a in (settings.gmail_user, settings.reply_to) if a}

    kept: list[Recipient] = []
    for recipient in recipients:
        if recipient.status == RecipientStatus.BLOCKED.value:
            # Counted apart from "already contacted": you excluded these on
            # purpose, and saying so is the difference between a number you
            # understand and one you have to go and investigate.
            summary.blacklisted += 1
            continue
        if recipient.status in UNREACHABLE:
            summary.already_contacted += 1
            continue
        if address_kind(recipient.local_part) in stopped:
            # The one subtraction the product makes on its own evidence. Held
            # back rather than blocked: the recipient's status is untouched, so
            # if the kind's record improves - or the threshold moves - these come
            # back on the next rebuild without anything being undone.
            summary.kind_stopped += 1
            continue
        if recipient.domain in undeliverable:
            # The domain publishes no MX record, so this is a bounce waiting to
            # happen - and a bounce is the part that costs sender reputation.
            # Counted separately from "already contacted" because it is not a
            # decision anybody made and it reverses itself if the domain gains
            # an MX record.
            summary.undeliverable += 1
            continue
        if recipient.quality == "suspect" and not include_suspect:
            # Unless you picked this exact address by name. Hand-picking a
            # suspect is the most deliberate thing the product lets you do -
            # `add_selection` even refuses an address that is not in the
            # database - and it was silently dropped anyway, so the pick
            # reported success and then sent nothing.
            #
            # Only the suspect gate yields. Blocked, already-contacted, your own
            # address and role addresses are all still refused: those mean
            # "never", and this one means "nobody has looked at it yet".
            if recipient.id not in picked:
                summary.suspect_skipped += 1
                continue
            summary.suspect_chosen += 1
        if recipient.email.strip().lower() in own:
            summary.own_address += 1
            continue
        if is_blocked_address(recipient.email):
            summary.role_address += 1
            continue
        kept.append(recipient)

    if one_per_domain:
        kept, trimmed, exempt = _one_per_domain(kept, chosen=picked)
        summary.per_domain_trimmed += trimmed
        summary.isp_exempt += exempt
    elif per_domain_cap:
        kept, trimmed, exempt = _cap_per_domain(kept, per_domain_cap, chosen=picked)
        summary.per_domain_trimmed += trimmed
        summary.isp_exempt += exempt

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


#: Send order, coarsest first. Ordering purely by address put every `contact@`
#: in the corpus next to each other, because they sort together - so a campaign
#: worked through them in one unbroken run and the hourly bounce rate went from
#: the list's real 8% to 29%, which paused the campaign. The addresses were not
#: the problem; sending them consecutively was.
#:
#: The order is also the order of usefulness, which is the same judgment
#: `ROLE_PREFERENCE` already makes and this deliberately reuses rather than
#: restates: an address at `rh@` reaches someone whose job is reading
#: applications, and `contact@` reaches a form.
#:
#: Measured on this corpus: 0% bounced at an HR role (of 6), 5.3% at a named
#: person (of 75), 16.0% at a catch-all (of 25). The first figure rests on six
#: addresses and is not worth much alone - it agrees with the second and with
#: the existing preference, which is why it is acted on.
HR_ROLES = ROLE_PREFERENCE[:ROLE_PREFERENCE.index("contact")]

#: Reaches a shared mailbox or a form. Not refused - just sent last.
CATCH_ALL = (
    "contact", "info", "contactez", "hello", "bonjour",
    "commercial", "admin", "sales", "support", "team",
)


#: What an address *is*, as one word.  The ordering ranks below are derived from
#: this rather than repeating the membership tests, because the same three
#: categories are now used for three jobs - deciding the send order, measuring
#: what each earns, and gating one that turns out to be bad - and three copies of
#: "is this a catch-all" is how two screens start disagreeing about the same
#: address.
KIND_HR = "hr"
KIND_NAMED = "named"
KIND_CATCH_ALL = "catch_all"

#: In the order they are worth your morning, which is also the send order.
KINDS = (KIND_HR, KIND_NAMED, KIND_CATCH_ALL)

_KIND_LABEL = {
    KIND_HR: "HR role",
    KIND_NAMED: "named person",
    KIND_CATCH_ALL: "catch-all",
}


def address_kind(local_part: str) -> str:
    """``hr``, ``named`` or ``catch_all`` for one local part.

    Matched exactly rather than by prefix like :func:`_role_rank`: this decides a
    category, not an exclusion, so a `contact.rh@` landing among the named people
    costs nothing, while a prefix match in SQL would cost a scan.
    """
    local = local_part.lower()
    if local in HR_ROLES:
        return KIND_HR
    if local in CATCH_ALL:
        return KIND_CATCH_ALL
    return KIND_NAMED


def kind_label(kind: str) -> str:
    return _KIND_LABEL.get(kind, kind)


def _kind_expr() -> Any:
    """:func:`address_kind` in SQL, for grouping outcomes by kind.

    The twin of :func:`_send_rank`, and held to the same answers as
    :func:`address_kind` by a test - a classification that disagrees with itself
    would mis-sort and mis-measure in the same breath.
    """
    return case(
        (Recipient.local_part.in_(HR_ROLES), KIND_HR),
        (Recipient.local_part.in_(CATCH_ALL), KIND_CATCH_ALL),
        else_=KIND_NAMED,
    )


def _kind_rank(recipient: Recipient) -> int:
    """The same 0/1/2 as :func:`_send_rank`, for sorting a list in memory.

    Both cap functions rebuild and re-sort the list, so ordering only in SQL was
    silently discarded: `_cap_per_domain` finished with `sort(key=email)` and put
    every `contact@` back together, which is the clustering this was meant to
    break up. The two expressions are checked against each other in the tests.
    """
    return KINDS.index(address_kind(recipient.local_part))


def _send_rank() -> Any:
    """0 for an HR role, 1 for a named person, 2 for a catch-all.

    Matched exactly rather than by prefix like :func:`_role_rank`: this decides
    an ordering, not an exclusion, so a `contact.rh@` landing in the middle group
    costs nothing, while doing the prefix match in SQL would cost a scan.
    """
    return case(
        (Recipient.local_part.in_(HR_ROLES), 0),
        (Recipient.local_part.in_(CATCH_ALL), 2),
        else_=1,
    )


def _spread(recipients: list[Recipient]) -> list[Recipient]:
    """Best first, but with the worst kind dealt through rather than piled up.

    Sorting strictly by kind puts the best addresses first, which sounds right
    and produces the wrong shape: catch-alls are a third of the queue, so they
    arrive as one block at the end and those days run at their own bounce rate -
    16% on the numbers so far - which would trip the sustained guard that exists
    to catch exactly that. A steady rate is kinder to the account than
    clean-then-spike, and it spreads the evidence over more days, which is what
    decides whether the kind is worth keeping at all.

    Spread **proportionally**, not at a fixed stride. A fixed "one every four"
    cannot be honoured when catch-alls are a third of the list - the arithmetic
    simply does not allow it - and the first version of this quietly dumped the
    remainder at the end, recreating the block it was written to remove. The
    stride is derived from the ratio instead, so the two sequences finish
    together and nothing is left over.

    HR roles still lead: they are the best on both bounce rate and reply rate,
    and the ordering within each group is unchanged.

    Ordering only. The send loop walks positions and is untouched, so there is
    no per-day counter and no new state to get wrong.
    """
    ranked = sorted(recipients, key=lambda r: (_kind_rank(r), r.email))
    catch_alls = [r for r in ranked if address_kind(r.local_part) == KIND_CATCH_ALL]
    others = [r for r in ranked if address_kind(r.local_part) != KIND_CATCH_ALL]
    if not catch_alls or not others:
        return ranked

    stride = len(others) / len(catch_alls)
    out: list[Recipient] = []
    placed = 0
    due = stride
    for index, recipient in enumerate(others, start=1):
        out.append(recipient)
        while placed < len(catch_alls) and index >= due:
            out.append(catch_alls[placed])
            placed += 1
            due += stride
    # Only reachable when catch-alls outnumber the rest, where no spreading can
    # help and the tail is the honest place for them.
    out.extend(catch_alls[placed:])
    return out


def _one_per_domain(
    recipients: list[Recipient], *, chosen: set[int] | None = None
) -> tuple[list[Recipient], int, int]:
    """One address per company, best role first.  Providers are exempt for the
    same reason as in :func:`_cap_per_domain`, and so is anything hand-picked."""
    chosen = chosen or set()
    best: dict[str, Recipient] = {}
    kept: list[Recipient] = []
    exempt = 0
    for recipient in recipients:
        if recipient.id in chosen:
            kept.append(recipient)
            continue
        if is_consumer_domain(recipient.domain):
            kept.append(recipient)
            exempt += 1
            continue
        current = best.get(recipient.domain)
        if current is None or _role_rank(recipient) < _role_rank(current):
            best[recipient.domain] = recipient
    kept.extend(best.values())
    return _spread(kept), len(recipients) - len(kept), exempt


def _cap_per_domain(
    recipients: list[Recipient], cap: int, *, chosen: set[int] | None = None
) -> tuple[list[Recipient], int, int]:
    """Keep at most ``cap`` addresses per company, best roles first.

    Returns ``(kept, trimmed, isp_exempt)``.

    A shared mailbox provider is not a company, and capping one as though it
    were is expensive: ``sampleisp.tn`` carries 348 addresses belonging to 348
    unrelated Tunisian businesses, and a cap of 2 discarded 346 of them. Across
    the corpus that silently removed 1,290 prospects - 21% of the list - and
    reported them as ordinary per-company trimming, so nothing looked wrong.

    ``chosen`` are addresses picked by name or typed in by hand. The cap exists
    to stop a scraped file mailing eight people at one firm; it has no business
    discarding three of the five you sat and typed, which it did silently -
    ``max_per_domain_per_campaign`` defaults to 2. They do not count toward the
    cap and do not consume it either, so a hand-added address never displaces a
    scraped one from the same company.
    """
    chosen = chosen or set()
    by_domain: dict[str, list[Recipient]] = {}
    kept: list[Recipient] = []
    for recipient in recipients:
        if recipient.id in chosen:
            kept.append(recipient)
            continue
        by_domain.setdefault(recipient.domain, []).append(recipient)

    exempt = 0
    for domain, group in by_domain.items():
        if is_consumer_domain(domain):
            kept.extend(group)
            exempt += len(group)
            continue
        group.sort(key=lambda r: (_role_rank(r), r.email))
        kept.extend(group[:cap])
    return _spread(kept), len(recipients) - len(kept), exempt


def summarise_selection(
    session: Session, campaign: Campaign, **kwargs: object
) -> SelectionSummary:
    _, summary = resolve_selection(session, campaign, **kwargs)  # type: ignore[arg-type]
    return summary
