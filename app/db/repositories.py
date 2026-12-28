"""Query helpers shared by the API, the CLI and the worker.

Kept out of the route handlers so the web UI and the command line answer
questions identically - the same filter means the same set of addresses whether
you clicked it or typed it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import Select, and_, case, func, or_, select
from sqlalchemy.orm import Session

from app.analysis import reply_model
from app.db.models import (
    Campaign,
    CampaignState,
    DailyCounter,
    DomainCheck,
    Event,
    Followup,
    QueueEntry,
    QueueState,
    Recipient,
    RecipientSource,
    RecipientStatus,
    Reply,
    ReplyKind,
    Send,
    SendStatus,
    Source,
    Template,
)


@dataclass(slots=True)
class RecipientFilter:
    """The filter set behind both the recipients table and a campaign selection.

    Every field is optional and they combine with AND, which is what makes
    "clean addresses from this file whose local part contains rh" expressible in
    one object that can be stored, replayed and shown back to you.
    """

    source: str | None = None
    quality: list[str] = field(default_factory=list)
    status: list[str] = field(default_factory=list)
    domain: str | None = None
    local_part: str | None = None
    search: str | None = None
    exclude_contacted: bool = True

    def to_payload(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "quality": list(self.quality),
            "status": list(self.status),
            "domain": self.domain,
            "local_part": self.local_part,
            "search": self.search,
            "exclude_contacted": self.exclude_contacted,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> RecipientFilter:
        return cls(
            source=payload.get("source"),
            quality=list(payload.get("quality") or []),
            status=list(payload.get("status") or []),
            domain=payload.get("domain"),
            local_part=payload.get("local_part"),
            search=payload.get("search"),
            exclude_contacted=bool(payload.get("exclude_contacted", True)),
        )


#: Statuses that put an address permanently out of reach.  Selecting one of
#: these is not a filter preference, it is a mistake we refuse to make.
UNREACHABLE = (
    RecipientStatus.SENT.value,
    RecipientStatus.BOUNCED.value,
    RecipientStatus.BLOCKED.value,
    RecipientStatus.REPLIED.value,
)


def _contains(column: Any, needle: str) -> Any:
    """Case-insensitive substring match, taken literally.

    ``%`` and ``_`` are LIKE metacharacters, so an unescaped search box made
    typing ``%`` match every row and ``_`` match any single character. Not an
    injection - the value is still bound - but a search that does not mean what
    it says.
    """
    escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return column.ilike(f"%{escaped}%", escape="\\")


def recipient_query(filters: RecipientFilter) -> Select[tuple[Recipient]]:
    stmt = select(Recipient)
    clauses = []

    if filters.source:
        # Through the join table, not Recipient.source_id: an address belongs to
        # every file it appears in, and half of them appear in several.
        stmt = stmt.join(
            RecipientSource, RecipientSource.recipient_id == Recipient.id
        ).join(Source, RecipientSource.source_id == Source.id)
        clauses.append(Source.filename == filters.source)
    if filters.quality:
        clauses.append(Recipient.quality.in_(filters.quality))
    if filters.status:
        clauses.append(Recipient.status.in_(filters.status))
    elif filters.exclude_contacted:
        clauses.append(Recipient.status.notin_(UNREACHABLE))
    if filters.domain:
        clauses.append(_contains(Recipient.domain, filters.domain.strip().lstrip("@")))
    if filters.local_part:
        clauses.append(_contains(Recipient.local_part, filters.local_part.strip()))
    if filters.search:
        needle = filters.search.strip()
        clauses.append(
            or_(_contains(Recipient.email, needle), _contains(Recipient.raw, needle))
        )

    if clauses:
        stmt = stmt.where(and_(*clauses))
    return stmt.order_by(Recipient.email)


def count_recipients(session: Session, filters: RecipientFilter) -> int:
    stmt = recipient_query(filters).order_by(None).with_only_columns(func.count(Recipient.id))
    return int(session.execute(stmt).scalar_one())


def list_recipients(
    session: Session, filters: RecipientFilter, *, limit: int = 100, offset: int = 0
) -> list[Recipient]:
    stmt = recipient_query(filters).limit(limit).offset(offset)
    return list(session.scalars(stmt))


def source_summary(session: Session) -> list[dict[str, Any]]:
    """Per-file counts for the source picker: how many of each quality, and how
    many have already been contacted."""
    rows = session.execute(
        select(
            Source.filename,
            Source.kind,
            Source.duplicate_of,
            # Written since the first migration and read by nothing until now,
            # so "when was this file last read" had no answer on any screen.
            Source.extracted_at,
            Recipient.quality,
            Recipient.status,
            func.count(Recipient.id),
        )
        .join(RecipientSource, RecipientSource.source_id == Source.id, isouter=True)
        .join(Recipient, Recipient.id == RecipientSource.recipient_id, isouter=True)
        .group_by(
            Source.filename,
            Source.kind,
            Source.duplicate_of,
            Source.extracted_at,
            Recipient.quality,
            Recipient.status,
        )
    ).all()

    summary: dict[str, dict[str, Any]] = {}
    quality: str | None  # None for a file with no addresses (outer join)
    for filename, kind, duplicate_of, extracted_at, quality, status, count in rows:
        entry = summary.setdefault(
            filename,
            {
                "filename": filename,
                "kind": kind,
                "duplicate_of": duplicate_of,
                "extracted_at": extracted_at.isoformat() if extracted_at else None,
                "clean": 0,
                "repaired": 0,
                "suspect": 0,
                "contacted": 0,
                "blocked": 0,
                "available": 0,
                "total": 0,
            },
        )
        if quality is None:
            continue
        entry[quality] = entry.get(quality, 0) + count
        entry["total"] += count
        # Blocked is its own number rather than part of "contacted". Both are
        # unreachable, but one means "they have heard from me" and the other
        # means "I decided never to write to them" - folding them together made
        # a file look busier than it is, and hid the count that answers "did my
        # blacklist actually take effect here?".
        if status == RecipientStatus.BLOCKED.value:
            entry["blocked"] += count
        elif status in UNREACHABLE:
            entry["contacted"] += count
        elif quality in ("clean", "repaired"):
            entry["available"] += count
    return sorted(summary.values(), key=lambda e: (-e["available"], e["filename"]))


# --- daily volume ----------------------------------------------------------


def sends_today(session: Session, day: date) -> int:
    counter = session.get(DailyCounter, day)
    return counter.count if counter else 0


def bump_daily_counter(session: Session, day: date, amount: int = 1) -> int:
    counter = session.get(DailyCounter, day)
    if counter is None:
        counter = DailyCounter(day=day, count=0)
        session.add(counter)
    counter.count += amount
    return counter.count


#: A gap this long means the account is cold again and the ramp should re-apply.
WARMUP_RESET_AFTER_DAYS = 14


def sending_days_before(session: Session, day: date) -> int:
    """How many days mail has actually gone out on, before ``day``.

    The warm-up ramp used to count *calendar* days since the first ever send, so
    sending once and pausing a week put the account straight onto the full quota
    - defeating the main protection against getting the account suspended. Days
    on which nothing was sent do not count as warm-up progress, and a long gap
    resets the ramp entirely.

    **Including the gap to** ``day`` **itself**, which this promised and did not
    do. The chain below only ever compared past sending days with each other, so
    the silence that matters most - the one between the last message and now -
    was the one gap it could not see. Stopping for six months and starting again
    returned the same index as stopping for one night, and the account went
    straight back to a full day's quota while cold. A mailbox provider judges the
    account by what it is doing this week, not by what it did before the break.
    """
    days = list(
        session.execute(
            select(DailyCounter.day)
            .where(DailyCounter.count > 0, DailyCounter.day < day)
            .order_by(DailyCounter.day)
        ).scalars()
    )
    if not days:
        return 0
    if (day - days[-1]).days > WARMUP_RESET_AFTER_DAYS:
        return 0

    recent = [days[-1]]
    for earlier, later in zip(reversed(days[:-1]), reversed(days[1:]), strict=True):
        if (later - earlier).days > WARMUP_RESET_AFTER_DAYS:
            break
        recent.append(earlier)
    return len(recent)


# --- campaign state --------------------------------------------------------


def running_campaign(session: Session) -> Campaign | None:
    stmt = select(Campaign).where(Campaign.state == CampaignState.RUNNING.value)
    return session.execute(stmt).scalars().first()


def next_queued_campaign(session: Session) -> Campaign | None:
    stmt = (
        select(Campaign)
        .where(Campaign.state == CampaignState.QUEUED.value)
        .order_by(Campaign.approved_at, Campaign.id)
    )
    return session.execute(stmt).scalars().first()


def next_pending_entry(session: Session, campaign_id: int) -> QueueEntry | None:
    stmt = (
        select(QueueEntry)
        .where(
            QueueEntry.campaign_id == campaign_id,
            QueueEntry.state == QueueState.PENDING.value,
        )
        .order_by(QueueEntry.position)
        .limit(1)
    )
    return session.execute(stmt).scalars().first()


def campaign_progress(session: Session, campaign_id: int) -> dict[str, int]:
    rows = (
        session.execute(
            select(QueueEntry.state, func.count(QueueEntry.id))
            .where(QueueEntry.campaign_id == campaign_id)
            .group_by(QueueEntry.state)
        )
        .tuples()
        .all()
    )
    counts: dict[str, int] = dict(rows)
    return {
        "total": sum(counts.values()),
        "pending": counts.get(QueueState.PENDING.value, 0),
        # Claimed and handed to SMTP, outcome not yet known.  Without this key
        # `total` sums every row while the four buckets miss one, so a campaign
        # mid-delivery reported "5 sent, 559 pending" out of 565.
        "sending": counts.get(QueueState.SENDING.value, 0),
        "sent": counts.get(QueueState.SENT.value, 0),
        "failed": counts.get(QueueState.FAILED.value, 0),
        "skipped": counts.get(QueueState.SKIPPED.value, 0),
    }


def next_send_step(session: Session, recipient_id: int) -> int:
    """The step a new initial send should use for this recipient.

    Normally 0.  After a deliberate re-contact the address already has a step-0
    row, and the uniqueness index would refuse a second one - so the re-contact
    is recorded one step past whatever exists, which is what it actually is: a
    further message, sent on purpose.
    """
    highest = session.execute(
        select(func.max(Send.step)).where(
            Send.recipient_id == recipient_id, Send.status == SendStatus.SENT.value
        )
    ).scalar()
    return 0 if highest is None else int(highest) + 1


def domain_sends(session: Session, domain: str) -> int:
    """How many people at this company have ever been mailed.

    Counted across all campaigns, not just the current one: splitting a list into
    two campaigns used to reset the per-company cap and let five people at the
    same company receive near-identical applications.
    """
    stmt = (
        select(func.count(Send.id))
        .join(Recipient, Send.recipient_id == Recipient.id)
        .where(Send.status == SendStatus.SENT.value, Recipient.domain == domain)
    )
    return int(session.execute(stmt).scalar_one())


# --- events ----------------------------------------------------------------


def record_event(
    session: Session,
    kind: str,
    message: str,
    *,
    level: str = "info",
    payload: dict[str, Any] | None = None,
) -> Event:
    event = Event(kind=kind, message=message, level=level, payload=payload or {})
    session.add(event)
    return event


#: A job saying it ran and had nothing to report.  Its own level so the feed can
#: leave it out in SQL: the reply scanner writes one every fifteen minutes, and
#: over-fetching and filtering in Python only moves the point at which ninety-six
#: heartbeats a day bury the one row that mattered.
DEBUG = "debug"


#: Delivery attempts before an alert is given up on. The alert job runs every
#: sixty seconds, so this is five minutes of trying - the outage that exposed
#: the problem lasted fifty-three seconds. Bounded rather than endless because a
#: channel that is genuinely misconfigured would otherwise retry for the life of
#: the process, holding every alert behind it.
#:
#: Defined here rather than in ``maintenance`` because both the loop that counts
#: attempts and the query that reports the result need it, and the maintenance
#: loop already imports this module while the reverse would be a cycle.
MAX_NOTIFY_ATTEMPTS = 5


def undelivered_alerts(session: Session) -> int:
    """Alerts that were given up on: tried, failed every time, never sent.

    Distinct from "not yet sent", which is the same row with attempts to spare.
    Worth a number on the screen because the failure is invisible otherwise -
    the alert exists in the feed and simply never reached your phone, which
    looks exactly like an alert that was never raised.
    """
    return int(
        session.execute(
            select(func.count(Event.id)).where(
                Event.notified.is_(False),
                Event.level.in_(("high", "critical")),
                Event.notify_attempts >= MAX_NOTIFY_ATTEMPTS,
            )
        ).scalar_one()
    )


def recent_events(
    session: Session, limit: int = 50, *, exclude_levels: tuple[str, ...] = ()
) -> list[Event]:
    stmt = select(Event).order_by(Event.ts.desc(), Event.id.desc())
    if exclude_levels:
        stmt = stmt.where(Event.level.not_in(exclude_levels))
    return list(session.execute(stmt.limit(limit)).scalars())


# --- statistics ------------------------------------------------------------


#: 0 for the initial message, 1 for any follow-up. Built once and reused, so
#: SELECT, GROUP BY and ORDER BY are the identical expression.
_STEP_GROUP = case((Send.step == 0, 0), else_=1).label("step_group")


def send_filters(
    *,
    days: int | None = None,
    campaign_id: int | None = None,
    step: int | None = None,
) -> list[Any]:
    """The predicates that narrow a statistic, in one place.

    Every query in :func:`send_stats` applies this list, because the previous
    arrangement applied its window to two of six outputs and left the rest
    lifetime. That is not a tidiness problem: ``bounce_rate`` divided a windowed
    numerator by a lifetime denominator, and the daily digest called
    ``send_stats(days=1)`` and then printed lifetime totals under the word
    "Yesterday".

    Returning a list rather than filtering inside each query is what makes the
    next statistic added here correct by default.
    """
    clauses: list[Any] = []
    if days is not None:
        clauses.append(Send.sent_at >= datetime.now() - timedelta(days=days))
    if campaign_id is not None:
        clauses.append(Send.campaign_id == campaign_id)
    if step is not None:
        # A negative step means "any follow-up". Follow-ups are steps 1..n and
        # `FOLLOWUP_DAYS` decides how many, so "follow-ups only" cannot be a
        # single number - with the default 7,21 it is steps 1 and 2. One
        # documented convention beats a second parameter that has to agree with
        # this one.
        clauses.append(Send.step > 0 if step < 0 else Send.step == step)
    return clauses


#: Replies listed beside the counts.  Enough to read a week of them at a glance;
#: the count beside the list says when there are more.
REPLY_LIST_LIMIT = 50


def replies_received(
    session: Session,
    *,
    days: int | None = None,
    campaign_id: int | None = None,
    step: int | None = None,
    limit: int = REPLY_LIST_LIMIT,
) -> list[dict[str, Any]]:
    """The replies these filters cover, newest first, with who sent them.

    Joined ``Reply`` -> ``Send`` on ``send_id``: that column ties a reply to the
    message that earned it, and therefore to a campaign, a date and a step. Going
    through ``send_filters`` rather than filtering here is what makes the list
    narrow with the rest of the screen instead of quietly showing everything.

    This is the only place replies are counted by *what arrived* rather than by
    ``Recipient.status``. The two disagree on purpose - an automatic reply never
    sets that status, so an out-of-office cannot cancel the follow-ups - and the
    disagreement was invisible: eight companies had answered campaign #9 and
    every number in the product said five.
    """
    rows = session.execute(
        select(
            Reply.from_email,
            Reply.kind,
            Reply.subject,
            Reply.received_at,
            Campaign.name,
            Reply.matched_by,
            Recipient.public_id,
            Reply.body,
        )
        .join(Send, Send.id == Reply.send_id)
        # Outer: a reply can arrive from an address in nobody's list - forwarded
        # internally, or sent from a personal account - and those are kept.
        .outerjoin(Recipient, Recipient.id == Reply.recipient_id)
        # Outer: a send with no campaign is still a send that earned a reply,
        # and dropping it would hide the reply rather than merely its context.
        .outerjoin(Campaign, Campaign.id == Send.campaign_id)
        .where(*send_filters(days=days, campaign_id=campaign_id, step=step))
        .order_by(Reply.received_at.desc(), Reply.id.desc())
        .limit(limit)
    ).all()
    return [
        {
            "email": from_email,
            "id": public,
            "kind": kind,
            "subject": subject,
            "campaign": campaign_name,
            "received_at": received_at.isoformat(timespec="seconds") if received_at else None,
            # Named here rather than left to each screen to re-derive from
            # `kind`, which is how two surfaces start disagreeing about what
            # counts as a reply.
            "automatic": kind == ReplyKind.AUTO.value,
            # Whether this reply named the message it answers or was attributed
            # to the most recent one. Shown, because a row built on a guess
            # should be distinguishable from one built on a header.
            "matched_by": matched or "recent",
            # A model's reading of a reply no rule recognised, or "". The kind stays
            # "unknown": nothing is filed, cancelled or blocked on the strength of it.
            "guess": reply_model.guess(body) if kind == ReplyKind.UNKNOWN.value else "",
        }
        for from_email, kind, subject, received_at, campaign_name, matched, public, body in rows
    ]


def reply_kinds(
    session: Session,
    *,
    days: int | None = None,
    campaign_id: int | None = None,
    step: int | None = None,
) -> dict[str, int]:
    """How many replies of each kind these filters cover.

    Counted rather than derived from :func:`replies_received`, which is capped -
    a campaign with sixty replies would otherwise chart fifty of them and call it
    the total.
    """
    rows = session.execute(
        select(Reply.kind, func.count(Reply.id))
        .join(Send, Send.id == Reply.send_id)
        .where(*send_filters(days=days, campaign_id=campaign_id, step=step))
        .group_by(Reply.kind)
    ).all()
    return {kind: int(count) for kind, count in rows}


def outcomes_by_kind(
    session: Session,
    *,
    days: int | None = None,
    campaign_id: int | None = None,
    step: int | None = None,
) -> list[dict[str, Any]]:
    """What each kind of address earns, and what it costs.

    `rh@` against a guessed `firstname.lastname@` against `contact@`: three very
    different bets, measured together as one number until now. The corpus is
    scraped, so most of what is in it is guessed, and whether the guessing is
    worth its bounce rate is the question this answers.

    Both rates come back with the sample they rest on. A bounce rate without its
    denominator is what invites acting on four bounces out of twenty-five, which
    is exactly the mistake this is meant to prevent rather than enable.

    Through ``send_filters`` like everything else in `send_stats`, so it narrows
    by campaign, period and message type - the property that makes a statistic
    added here correct by default rather than quietly global.
    """
    from app.campaigns.selection import KINDS, _kind_expr, kind_label
    from app.sending.policy import wilson_lower_bound

    kind = _kind_expr().label("kind")
    contacted_states = (SendStatus.SENT.value, SendStatus.BOUNCED.value)
    rows = session.execute(
        select(
            kind,
            func.count(func.distinct(Recipient.id)),
            func.count(func.distinct(
                case((Recipient.status == RecipientStatus.BOUNCED.value, Recipient.id))
            )),
            func.count(func.distinct(
                case((Recipient.status == RecipientStatus.REPLIED.value, Recipient.id))
            )),
        )
        .join(Send, Send.recipient_id == Recipient.id)
        .where(
            Send.status.in_(contacted_states),
            *send_filters(days=days, campaign_id=campaign_id, step=step),
        )
        .group_by(kind)
    ).all()

    found = {str(k): (int(c), int(b), int(r)) for k, c, b, r in rows}
    out = []
    for name in KINDS:
        contacted, bounced, replied = found.get(name, (0, 0, 0))
        out.append({
            "kind": name,
            "label": kind_label(name),
            "contacted": contacted,
            "bounced": bounced,
            "replied": replied,
            "bounce_rate": round(bounced / contacted, 4) if contacted else 0.0,
            "reply_rate": round(replied / contacted, 4) if contacted else 0.0,
            # The number the gate reads. Shown too, because "16%" and "at least
            # 6%" are different claims and only the second one is defensible.
            "bounce_floor": round(wilson_lower_bound(bounced, contacted), 4),
        })
    return out


def send_stats(
    session: Session,
    days: int | None = 30,
    *,
    campaign_id: int | None = None,
    step: int | None = None,
) -> dict[str, Any]:
    """Sending outcomes, narrowed the same way in every number returned.

    ``days=None`` means all time - which is what ``mailer status`` asks for, so
    its "Totals" line keeps meaning totals now that the window actually applies.

    ``step`` is 0 for the initial message and 1..n for follow-ups, and answers
    the question behind having follow-ups at all: whether they earn replies.
    """
    where = send_filters(days=days, campaign_id=campaign_id, step=step)
    sent_only = [*where, Send.status == SendStatus.SENT.value]

    by_status: dict[str, int] = dict(
        session.execute(
            select(Send.status, func.count(Send.id)).where(*where).group_by(Send.status)
        )
        .tuples()
        .all()
    )

    # Replies as well as volume. The panel above this claims to show "which of
    # your files is actually producing contacts" and showed only how many
    # messages each produced - a number you chose, not a result. Which file is
    # worth re-scraping is the question, and it had no answer anywhere.
    #
    # Attribution stays on `Recipient.source_id`, the first file an address was
    # seen in, rather than the `recipient_sources` many-to-many. 51% of this
    # corpus appears in more than one file, so crediting every one of them would
    # make the column overcount the total - and would silently change the `Sent`
    # number already on screen.
    # Bounces per file as well as replies. Which file is worth re-scraping and
    # which one is poisoning the list are the same question asked twice, and only
    # half of it could be answered: a scraped file full of dead addresses is the
    # single most likely way this account gets suspended, and nothing counted
    # them per file.
    #
    # Counted over people rather than send rows, matching `bounce_rate` above.
    by_source = [
        {
            "source": filename or "unknown",
            "sent": sent,
            "contacted": people,
            "replied": replied_here,
            "bounced": bounced_here,
            "reply_rate": round(replied_here / people, 4) if people else 0.0,
            "bounce_rate": round(bounced_here / people, 4) if people else 0.0,
        }
        for filename, sent, people, replied_here, bounced_here in session.execute(
            select(
                Source.filename,
                func.count(Send.id),
                func.count(func.distinct(Send.recipient_id)),
                func.count(
                    func.distinct(
                        case((Recipient.status == RecipientStatus.REPLIED.value, Recipient.id))
                    )
                ),
                func.count(
                    func.distinct(
                        case((Recipient.status == RecipientStatus.BOUNCED.value, Recipient.id))
                    )
                ),
            )
            .join(Recipient, Send.recipient_id == Recipient.id)
            .join(Source, Recipient.source_id == Source.id, isouter=True)
            .where(*sent_only)
            .group_by(Source.filename)
            .order_by(func.count(Send.id).desc())
        ).all()
    ]

    # Initial messages against follow-ups. `Send.step` has always carried this
    # and nothing read it, so "are the follow-ups earning their keep?" - the
    # question behind having follow-ups at all - could not be answered.
    #
    # Replies counted through `Reply.send_id`, like `variant_performance`, and
    # for the same reason: this used to count `Recipient.status == 'replied'`,
    # so one person who replied scored a reply for the initial row *and* the
    # follow-ups row, and the comparison this panel exists to make was between
    # two inflated numbers. Nothing could be concluded from it.
    #
    # Bounces alongside, which the panel never had: a follow-up cannot bounce for
    # a reason the initial did not, so a difference here means the list decayed
    # between the two - which is a fact about timing, not about the message.
    by_step = [
        {
            "group": "initial" if step_group == 0 else "follow-ups",
            "sent": sent,
            "replied": replied_here,
            "bounced": bounced_here,
            "reply_rate": round(replied_here / sent, 4) if sent else 0.0,
            "bounce_rate": round(bounced_here / sent, 4) if sent else 0.0,
        }
        for step_group, sent, replied_here, bounced_here in session.execute(
            select(
                _STEP_GROUP,
                func.count(func.distinct(Send.id)),
                func.count(func.distinct(Reply.id)),
                func.count(func.distinct(
                    case((Send.status == SendStatus.BOUNCED.value, Send.id))
                )),
            )
            .join(
                Reply,
                (Reply.send_id == Send.id) & (Reply.kind != ReplyKind.AUTO.value),
                isouter=True,
            )
            .where(
                Send.status.in_((SendStatus.SENT.value, SendStatus.BOUNCED.value)),
                *send_filters(days=days, campaign_id=campaign_id, step=step),
            )
            # The same expression *object*, not three copies of it. Written out
            # three times, SQLAlchemy binds a fresh set of parameters for each,
            # and Postgres then sees the GROUP BY as a different expression from
            # the SELECT and refuses. SQLite accepts it, so the tests passed and
            # only the real database complained.
            .group_by(_STEP_GROUP)
            .order_by(_STEP_GROUP)
        ).all()
    ]

    by_template = variant_performance(
        session, campaign_id=campaign_id, days=days, step=step
    )

    # Counted through `Send`, not off the recipients table.  It used to be a bare
    # `count(Recipient.id) where status = 'replied'`, joined to nothing - so it
    # could not be narrowed by window, campaign or step at all, and no filter
    # applied to it. `daily_activity` already counts replies this way.
    #
    # `distinct` because a recipient with an initial message and two follow-ups
    # has three send rows and is still one reply.
    replied = int(
        session.execute(
            select(func.count(func.distinct(Send.recipient_id)))
            .join(Recipient, Send.recipient_id == Recipient.id)
            .where(*sent_only, Recipient.status == RecipientStatus.REPLIED.value)
        ).scalar_one()
    )
    sent_total = int(
        session.execute(select(func.count(Send.id)).where(*sent_only)).scalar_one()
    )
    # People, not send rows. `sent_total` counts messages - a recipient with an
    # initial and two follow-ups is three of them - and that is the right
    # denominator for "how much mail went out" and the wrong one for every rate
    # about what happened to a person.
    #
    # Bounced counts as contacted: the message left, and the bounce is what came
    # back. Counting only `sent` rows would put a bounced address in the
    # numerator of the bounce rate and leave it out of the denominator, which is
    # the shape of error this whole change exists to remove.
    contacted = int(
        session.execute(
            select(func.count(func.distinct(Send.recipient_id))).where(
                *where,
                Send.status.in_((SendStatus.SENT.value, SendStatus.BOUNCED.value)),
            )
        ).scalar_one()
    )
    # Bounced addresses, counted the same way, so the numerator and denominator
    # are the same kind of thing. Three surfaces used to divide three different
    # numerators by three different denominators and print all of them as "bounce
    # rate": send rows here, people on the dashboard, and the last hour's send
    # rows in the auto-pause check.
    bounced = int(
        session.execute(
            select(func.count(func.distinct(Send.recipient_id))).where(
                *where, Send.status == SendStatus.BOUNCED.value
            )
        ).scalar_one()
    )

    # What actually arrived, narrowed by the same filters as everything else.
    # `replied` above counts *people* - a recipient whose status is `replied` -
    # and an automatic reply never sets that status, so the two numbers differ on
    # purpose and used to differ invisibly.
    kinds = reply_kinds(session, days=days, campaign_id=campaign_id, step=step)

    return {
        "by_status": by_status,
        "by_source": by_source[:20],
        "by_step": by_step,
        "by_template": by_template,
        "by_kind": outcomes_by_kind(
            session, days=days, campaign_id=campaign_id, step=step
        ),
        "by_reply_kind": kinds,
        # Why they bounced, and whether the MX sweep could have known. The rate
        # was charted three ways and none of them said what kind of problem it
        # is - the difference between "clean the list" and "stop sending".
        "by_bounce_reason": bounces_by_reason(
            session, days=days, campaign_id=campaign_id, step=step
        ),
        "by_bounce_mx": bounces_by_mx(
            session, days=days, campaign_id=campaign_id, step=step
        ),
        "reply_attribution": reply_attribution(
            session, days=days, campaign_id=campaign_id, step=step
        ),
        "replies_total": sum(kinds.values()),
        "replies_auto": kinds.get(ReplyKind.AUTO.value, 0),
        "repliers": replies_received(
            session, days=days, campaign_id=campaign_id, step=step
        ),
        # The Stats screen used to take these two from `/dashboard`, which knows
        # nothing about any filter - so filtering narrowed the tables while the
        # charts above them kept showing everything.
        "variants": by_template,
        "daily": daily_activity(session, days=days or 30, campaign_id=campaign_id, step=step),
        "sent_total": sent_total,
        # How big the list is, so "how far through am I" can be answered from
        # this one payload. Deliberately not narrowed by the filters: the size
        # of the list is not a property of a campaign or a date range, and
        # scaling the curve against itself would make any progress look
        # finished.
        "list_total": int(
            session.execute(select(func.count(Recipient.id))).scalar_one()
        ),
        "replied": replied,
        "bounced": bounced,
        #: People written to, which is what both rates below divide by.
        "contacted": contacted,
        # Both rates over people, not send rows. `bounce_rate` used to divide a
        # windowed numerator by a lifetime one; then it divided bounced people by
        # sent *messages*, so a list that got two follow-ups each looked half as
        # bad as the same list with none. A bounce is a property of an address:
        # someone who bounces bounces once however often they were written to.
        "reply_rate": round(replied / contacted, 4) if contacted else 0.0,
        "bounce_rate": round(bounced / contacted, 4) if contacted else 0.0,
        "filters": {"days": days, "campaign_id": campaign_id, "step": step},
    }


def campaigns_overview(session: Session) -> list[dict[str, Any]]:
    """Every campaign with what it has produced, newest first.

    One query rather than ``campaign_outcome`` per campaign: this answers the
    mail command, which runs on a phone against however many campaigns exist, and
    a per-campaign round trip would make the answer arrive slower the longer you
    have been using the product.

    Campaigns that never sent anything are included with zeroes. A draft you
    started and abandoned is exactly the thing you want named when you ask what
    is going on, and a query built from ``sends`` alone drops it.
    """
    sent = (
        select(
            Send.campaign_id.label("cid"),
            func.count(Send.id).label("sent"),
            func.count(func.distinct(
                case((Recipient.status == RecipientStatus.REPLIED.value, Send.recipient_id))
            )).label("replied"),
        )
        .join(Recipient, Recipient.id == Send.recipient_id)
        .where(Send.status == SendStatus.SENT.value)
        .group_by(Send.campaign_id)
        .subquery()
    )
    rows = session.execute(
        select(
            Campaign.id,
            Campaign.name,
            Campaign.state,
            Campaign.created_at,
            func.coalesce(sent.c.sent, 0),
            func.coalesce(sent.c.replied, 0),
        )
        .outerjoin(sent, sent.c.cid == Campaign.id)
        .order_by(Campaign.id.desc())
    ).all()
    return [
        {
            "id": campaign_id,
            "name": name,
            "state": state,
            "created_at": created.isoformat(timespec="seconds") if created else None,
            "sent": int(sent_count),
            "replied": int(replied_count),
        }
        for campaign_id, name, state, created, sent_count, replied_count in rows
    ]


def campaign_outcome(session: Session, campaign_id: int) -> dict[str, Any]:
    """What one campaign actually produced.

    A campaign was modelled as a thing that *runs* - rich vocabulary for getting
    it started, none at all for what it achieved. It carries ``approved_at`` and
    ``finished_at`` and had no notion of a result, which is why the finish
    notification could only report queue mechanics and why the Stats screen could
    not answer "how did that one do".

    One shape, used by the finish message, the delayed results message, the Stats
    filter and the report panel - four surfaces that would otherwise each grow
    their own arithmetic and drift apart, as ``send_stats`` already had.

    The span is measured from the first and last message actually sent, not from
    ``approved_at``: a campaign approved on Monday to start on Friday did not run
    for five days.
    """
    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        raise ValueError(f"campaign {campaign_id} not found")

    stats = send_stats(session, days=None, campaign_id=campaign_id)
    progress = campaign_progress(session, campaign_id)

    span = session.execute(
        select(func.min(Send.sent_at), func.max(Send.sent_at)).where(
            Send.campaign_id == campaign_id, Send.status == SendStatus.SENT.value
        )
    ).one()
    first_send, last_send = span

    # Follow-ups belonging to this campaign, not the global count: `Followup`
    # carries `campaign_id` and nothing was reading it.
    pending = and_(Followup.sent_at.is_(None), Followup.cancelled_at.is_(None))

    def tally(condition: Any) -> Any:
        return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)

    followups = session.execute(
        select(
            tally(pending),
            tally(Followup.sent_at.is_not(None)),
            tally(Followup.cancelled_at.is_not(None)),
            func.min(case((pending, Followup.due_at))),
        ).where(Followup.campaign_id == campaign_id)
    ).one()

    return {
        "id": campaign.id,
        "name": campaign.name,
        "state": campaign.state,
        "dry_run": campaign.dry_run,
        "ab_test": campaign.ab_test,
        "queued": progress["total"],
        "sent": stats["sent_total"],
        "failed": progress["failed"],
        "skipped": progress["skipped"],
        "pending": progress["pending"],
        "bounced": stats["bounced"],
        # `replied` and `reply_rate` count *people*: a recipient whose status is
        # `replied`. An automatic reply never sets that status, so folding those
        # in would inflate the one number that says whether any of this works.
        "replied": stats["replied"],
        "reply_rate": stats["reply_rate"],
        "bounce_rate": stats["bounce_rate"],
        # Taken from `send_stats`, not counted again here. This function grew its
        # own copy first, and one day later the Stats screen and the campaign
        # screen were describing the same campaign differently - which is the
        # exact drift the docstring above warns about, arriving by the exact
        # route it names.
        "replies_total": stats["replies_total"],
        "replies_auto": stats["replies_auto"],
        "by_reply_kind": stats["by_reply_kind"],
        "repliers": stats["repliers"],
        "first_send": first_send.isoformat(timespec="seconds") if first_send else None,
        "last_send": last_send.isoformat(timespec="seconds") if last_send else None,
        # Calendar days the sending spanned, counting the first: a campaign that
        # sent everything in one afternoon ran for one day, not zero.
        "days": ((last_send.date() - first_send.date()).days + 1)
        if first_send and last_send
        else 0,
        "finished_at": campaign.finished_at.isoformat(timespec="seconds")
        if campaign.finished_at
        else None,
        "followups": {
            "scheduled": int(followups[0]),
            "sent": int(followups[1]),
            "cancelled": int(followups[2]),
            "next_due": followups[3].isoformat(timespec="seconds") if followups[3] else None,
        },
        "variants": stats["variants"],
    }



def recent_bounce_rate(
    session: Session, hours: int = 1, *, days: int | None = None
) -> tuple[int, int]:
    """``(bounced, contacted)`` in the last ``hours``, or the last ``days``.

    People, not send rows, and the same pair `send_stats` divides - so the
    threshold that pauses a campaign means the number the screens show. It used
    to count send rows, which made the check read lower than the dashboard by
    exactly the follow-up ratio: the same bad list looked safer the longer it had
    been running.

    The ``days`` window exists because the hourly one answers a different
    question. An hour catches a bad batch; a week is the rate the account is
    actually judged on, and nothing measured it.
    """
    since = (
        datetime.now() - timedelta(days=days)
        if days is not None
        else datetime.now() - timedelta(hours=hours)
    )

    def people(*statuses: str) -> int:
        return int(
            session.execute(
                select(func.count(func.distinct(Send.recipient_id))).where(
                    Send.sent_at >= since, Send.status.in_(statuses)
                )
            ).scalar_one()
        )

    bounced = people(SendStatus.BOUNCED.value)
    contacted = people(SendStatus.SENT.value, SendStatus.BOUNCED.value)
    return bounced, contacted


def bounces_by_reason(
    session: Session,
    *,
    days: int | None = None,
    campaign_id: int | None = None,
    step: int | None = None,
) -> list[dict[str, Any]]:
    """Why addresses bounced, counted by reason.

    The bounce *rate* has been charted three ways since the guard was built -
    daily, per source file, per address kind - and the reason was not recorded
    at all, so all three answer "how much" and none answers "what kind of
    problem". They call for opposite responses: a rate made of ``no_mailbox``
    says the addresses are guesses, and a rate made of ``blocked`` says the
    account is in trouble and sending more will make it worse.

    Rows written before the reason existed come back as ``unrecorded`` rather
    than being folded into ``unknown``. "We did not look" and "we looked and
    could not tell" are different statements, and merging them would make the
    chart claim knowledge it does not have.
    """
    from app.inbox.bounces import UNKNOWN_REASON

    labels = {
        "no_mailbox": "No such mailbox",
        "no_domain": "No such domain",
        "mailbox_full": "Mailbox full",
        "blocked": "Blocked or filtered",
        UNKNOWN_REASON: "Could not tell",
        "": "Not recorded",
    }
    implications = {
        "no_mailbox": "the address was guessed wrong - a list-quality problem",
        "no_domain": "the domain is dead; the MX sweep should be catching these",
        "mailbox_full": "temporary. The address is fine and worth retrying later",
        "blocked": "a reputation problem, not a list problem. Sending more makes it worse",
        UNKNOWN_REASON: "the bounce carried no code this could read",
        "": "recorded before the reason was kept - re-read the inbox to fill these in",
    }

    rows = session.execute(
        select(Send.bounce_reason, func.count(Send.id))
        .where(
            Send.status == SendStatus.BOUNCED.value,
            *send_filters(days=days, campaign_id=campaign_id, step=step),
        )
        .group_by(Send.bounce_reason)
    ).all()

    total = sum(int(count) for _, count in rows)
    return [
        {
            "reason": str(reason or ""),
            "label": labels.get(str(reason or ""), str(reason)),
            "means": implications.get(str(reason or ""), ""),
            "count": int(count),
            "share": round(int(count) / total, 4) if total else 0.0,
        }
        for reason, count in sorted(rows, key=lambda r: -int(r[1]))
    ]


def reply_observations(
    session: Session,
    *,
    days: int | None = None,
    campaign_id: int | None = None,
    step: int | None = None,
) -> tuple[list[tuple[float, bool]], list[float]]:
    """``(observations, still_waiting)`` in hours, for the reply curve.

    Every message sent is one observation. For the ones that were answered the
    clock stops at the reply; for the rest it stops *now*, and those are the
    censored ones - not refusals, just people who have not replied yet. The
    distinction is the whole reason a survival estimator is used here rather than
    a rate.

    ``still_waiting`` is the elapsed time of the unanswered ones on their own,
    because ``still_to_come`` needs to ask of each "how much of the curve has
    this person not yet had a chance to move through?".

    Automatic replies are not answers and do not stop the clock. An
    out-of-office proves the address works and tells you nothing about whether
    the company will write back, so those recipients stay under observation.

    Timed from the **most recent** message, not the first. A follow-up is a
    fresh chance at a reply, and measuring from first contact instead puts
    somebody written to again this morning three weeks along the curve - past
    every point where a reply has ever been seen, contributing nothing to what
    is still expected. That is how a batch of fifty follow-ups sent hours ago
    came out as zero replies owed.
    """
    # Each reply timed against the message it actually answers, which
    # `Reply.send_id` names - so a reply to a follow-up is measured from that
    # follow-up rather than from a first message three weeks earlier.
    answered: dict[int, float] = {}
    replied_at: datetime | None
    sent_at: datetime | None
    for recipient_id, replied_at, sent_at in session.execute(
        select(Send.recipient_id, Reply.received_at, Send.sent_at)
        .join(Reply, Reply.send_id == Send.id)
        .where(Reply.kind != ReplyKind.AUTO.value, *send_filters(
            days=days, campaign_id=campaign_id, step=step))
    ).all():
        if replied_at is None or sent_at is None:
            continue
        hours = (replied_at - sent_at).total_seconds() / 3600
        # A reply cannot predate its send. Migration 0011 put the two timestamps
        # on one clock, so anything still negative is a reply matched to the
        # wrong message by the recency fallback - dropped rather than allowed to
        # bend the curve backwards.
        if hours < 0:
            continue
        # Their quickest answer, if a company somehow answered twice.
        previous = answered.get(int(recipient_id))
        answered[int(recipient_id)] = min(previous, hours) if previous else hours

    now = datetime.now()
    observations: list[tuple[float, bool]] = []
    waiting: list[float] = []

    for recipient_id, sent_at in session.execute(
        select(Send.recipient_id, func.max(Send.sent_at))
        .where(Send.status == SendStatus.SENT.value, *send_filters(
            days=days, campaign_id=campaign_id, step=step))
        .group_by(Send.recipient_id)
    ).all():
        if sent_at is None:
            continue
        replied = answered.get(int(recipient_id))
        if replied is not None:
            observations.append((round(replied, 3), True))
            continue
        hours = (now - sent_at).total_seconds() / 3600
        if hours >= 0:
            observations.append((round(hours, 3), False))
            waiting.append(round(hours, 3))

    return (observations, waiting)


def daily_outcomes(
    session: Session,
    *,
    days: int | None = None,
    campaign_id: int | None = None,
    step: int | None = None,
) -> list[tuple[str, int, int, int]]:
    """``(day, contacted, bounced, replied)`` per sending day, oldest first.

    The subgroups the control chart reads and the rows the cohort table shows.
    Contacted counts people reached that day - sent plus bounced, the same
    denominator every other rate here divides by, so the chart and the screens
    cannot disagree about what a day's bounce rate was.
    """
    day = func.date(Send.sent_at)
    rows = session.execute(
        select(
            day,
            func.count(func.distinct(Send.recipient_id)),
            func.count(func.distinct(
                case((Send.status == SendStatus.BOUNCED.value, Send.recipient_id))
            )),
            func.count(func.distinct(
                case((Recipient.status == RecipientStatus.REPLIED.value, Send.recipient_id))
            )),
        )
        .join(Recipient, Recipient.id == Send.recipient_id)
        .where(
            Send.status.in_((SendStatus.SENT.value, SendStatus.BOUNCED.value)),
            *send_filters(days=days, campaign_id=campaign_id, step=step),
        )
        .group_by(day)
        .order_by(day)
    ).all()
    return [(str(d), int(c), int(b), int(r)) for d, c, b, r in rows]


def followup_sends_today(session: Session, day: date) -> int:
    """Messages sent today that were follow-ups rather than campaign sends.

    The dashboard counts every send in one number and shows "Nothing running"
    beside it whenever no campaign is active - so a paused campaign could send
    fifty follow-ups under a heading saying nothing was happening. They are
    genuinely different work: a campaign send goes to somebody new, a follow-up
    goes to somebody already written to, and only the first is stopped by
    pausing a campaign.
    """
    return int(
        session.execute(
            select(func.count(Send.id)).where(
                Send.status == SendStatus.SENT.value,
                Send.step > 0,
                func.date(Send.sent_at) == day,
            )
        ).scalar_one()
    )


def blocked_share(session: Session, *, days: int = 7) -> tuple[int, int]:
    """``(blocked, bounced)`` over the window - the reputation half of a rate.

    A bounce rate answers "how many", and two rates of the same size can mean
    opposite things. Addresses that do not exist are a fact about the list and
    the response is a better list. Messages refused as *policy* are a fact about
    the sender, and the response is to stop sending on every path at once.

    Only this second number may gate follow-ups, and the reason is a deadlock.
    Follow-ups go to addresses that accepted a message a week ago, so they rarely
    fail - which means they are the cheapest way to add contacted recipients and
    bring a sustained rate back under its line. Gate them on that rate and the
    list freezes above the line permanently, held there by the guard meant to
    protect it. Gate them on refusals and nothing is frozen: a refused sender
    should stop, and a list of guesses should not stop the messages that are
    already landing.
    """
    rows = session.execute(
        select(Send.bounce_reason, func.count(Send.id))
        .where(Send.status == SendStatus.BOUNCED.value, *send_filters(days=days))
        .group_by(Send.bounce_reason)
    ).all()
    counts = {str(reason or ""): int(count) for reason, count in rows}
    return counts.get("blocked", 0), sum(counts.values())


def bounces_by_mx(
    session: Session,
    *,
    days: int | None = None,
    campaign_id: int | None = None,
    step: int | None = None,
) -> list[dict[str, Any]]:
    """Bounces split by what the MX sweep knew about the domain.

    The sweep runs every three hours and nothing has ever measured whether it
    earns its keep. Three answers, and each says something different:

    * **no MX** - the sweep knew and the message went anyway. A bug worth
      finding, since the whole point of the sweep is that these never send.
    * **not checked** - the lookup failed or never ran. Unknown always sends, by
      design; this is the share that says how often that costs something.
    * **live domain** - the domain accepts mail and the mailbox did not exist.
      No DNS check could have prevented these, which makes this the honest
      measure of how much of the bounce rate is guessed addresses.
    """
    rows = session.execute(
        select(DomainCheck.has_mx, func.count(func.distinct(Send.id)))
        .select_from(Send)
        .join(Recipient, Send.recipient_id == Recipient.id)
        .join(DomainCheck, DomainCheck.domain == Recipient.domain, isouter=True)
        .where(
            Send.status == SendStatus.BOUNCED.value,
            *send_filters(days=days, campaign_id=campaign_id, step=step),
        )
        .group_by(DomainCheck.has_mx)
    ).all()

    known = {
        True: ("Live domain", "no DNS check could have caught these - the mailbox "
                              "does not exist, so the address was a guess"),
        False: ("No MX record", "the sweep knew this domain was dead and the message "
                                "went anyway - worth investigating"),
        None: ("Not checked", "the lookup failed or had not run. Unknown always sends, "
                              "deliberately, and this is what that costs"),
    }
    total = sum(int(count) for _, count in rows)
    return [
        {
            "state": "live" if has_mx else "dead" if has_mx is False else "unknown",
            "label": known[has_mx][0],
            "means": known[has_mx][1],
            "count": int(count),
            "share": round(int(count) / total, 4) if total else 0.0,
        }
        for has_mx, count in sorted(rows, key=lambda r: -int(r[1]))
    ]


def reply_attribution(
    session: Session,
    *,
    days: int | None = None,
    campaign_id: int | None = None,
    step: int | None = None,
) -> dict[str, int]:
    """How the replies in view were matched to the message they answer.

    ``in_reply_to`` and ``references`` are the reply naming the message;
    ``recent`` is the fallback guess, kept because losing the attribution would
    be worse. A figure built partly on inference should say so on the screen and
    not only in a docstring - and every reply stored before sends recorded their
    ``Message-ID`` is the third kind, which is honest rather than embarrassing.
    """
    rows = session.execute(
        select(Reply.matched_by, func.count(Reply.id))
        .join(Send, Send.id == Reply.send_id)
        .where(
            Reply.kind != ReplyKind.AUTO.value,
            *send_filters(days=days, campaign_id=campaign_id, step=step),
        )
        .group_by(Reply.matched_by)
    ).all()
    return {str(matched or "recent"): int(count) for matched, count in rows}


def thread_of(session: Session, recipient_id: int) -> tuple[str, str]:
    """``(in_reply_to, references)`` for the next message to this person.

    The parent is the most recent message we actually sent them; the chain is
    every message in the conversation, oldest first, which is what ``References``
    is defined to carry. A client that reads only ``In-Reply-To`` threads
    correctly from the first; one that reads ``References`` threads reliably
    even when a message in the middle was deleted.

    Both empty when there is nothing to answer - a first message starts its own
    thread, and an empty ``In-Reply-To`` header is worse than no header at all.

    Rows with no ``message_id`` are skipped rather than dropping the chain: those
    are sends from before ids were recorded, and threading onto what remains is
    better than starting a new conversation because the oldest link is missing.
    """
    ids = [
        message_id
        for (message_id,) in session.execute(
            select(Send.message_id)
            .where(
                Send.recipient_id == recipient_id,
                Send.status == SendStatus.SENT.value,
                Send.message_id != "",
            )
            .order_by(Send.sent_at)
        ).all()
    ]
    if not ids:
        return "", ""
    return ids[-1], " ".join(ids)


#: How far ahead the forecast looks. Long enough to cover a week aging out twice
#: over, short enough that the tail - where the window holds almost nothing and
#: the guard has abstained for days - is not presented as a plan.
FORECAST_DAYS = 8


def bounce_forecast(
    session: Session,
    limits: Any = None,
    *,
    days: int = FORECAST_DAYS,
    now: datetime | None = None,
    window_days: int = 7,
) -> dict[str, Any]:
    """When the sustained guard stops blocking, and what it reads until then.

    A paused campaign sends nothing, so every future window is just today's rows
    with the old ones dropping out - which makes this exactly computable rather
    than a projection. Per person, the last send that counts and the last send
    that bounced; a window opening at *S* still holds them when that timestamp is
    ``>= S``. That is the same rule :func:`recent_bounce_rate` applies, expressed
    per-recipient so it can be re-asked at any future instant, and the two are
    asserted to agree for right now.

    ``clears_at`` is found at the boundary instants themselves - each person's
    timestamp plus the window - not by sampling a day at a time. The window is a
    rolling seven days ending *now*, so the block lifts partway through a day,
    and a date alone would be wrong twice over: reading the same forecast in the
    evening and the next morning gives different answers for the same date.

    Not narrowed by campaign or period. The guard reads the whole account, so a
    forecast filtered to one campaign would describe a rule that does not exist -
    the same reason ``capped`` is unfiltered in :func:`daily_activity`.
    """
    from app.sending.policy import (
        BLOCKS,
        CLEAR,
        HealthLimits,
        guard_state,
        wilson_lower_bound,
        wilson_upper_bound,
    )

    limits = limits or HealthLimits()
    now = now or datetime.now()
    span = timedelta(days=window_days)

    def last_seen(*statuses: str) -> list[datetime]:
        rows = session.execute(
            select(Send.recipient_id, func.max(Send.sent_at))
            .where(Send.status.in_(statuses))
            .group_by(Send.recipient_id)
        ).all()
        return sorted(stamp for _, stamp in rows if stamp is not None)

    bounced_at = last_seen(SendStatus.BOUNCED.value)
    contacted_at = last_seen(SendStatus.SENT.value, SendStatus.BOUNCED.value)

    def reading(at: datetime) -> tuple[int, int]:
        opens = at - span
        return (
            sum(1 for stamp in bounced_at if stamp >= opens),
            sum(1 for stamp in contacted_at if stamp >= opens),
        )

    def describe(at: datetime, previous: tuple[int, int] | None) -> dict[str, Any]:
        bounced, contacted = reading(at)
        return {
            "day": at.date().isoformat(),
            "at": at.isoformat(timespec="seconds"),
            "bounced": bounced,
            "contacted": contacted,
            "rate": round(bounced / contacted, 4) if contacted else 0.0,
            "state": guard_state(bounced, contacted, limits),
            "low": round(wilson_lower_bound(bounced, contacted), 4),
            "high": round(wilson_upper_bound(bounced, contacted), 4),
            # The measured delta from the row above, never "day X ages out": the
            # window is a timestamp, so one calendar day's sends leave across two
            # rows whenever the reading instant falls inside the send window.
            "ages_out": (
                None if previous is None
                else {"people": previous[1] - contacted, "bounced": previous[0] - bounced}
            ),
        }

    rows: list[dict[str, Any]] = []
    previous: tuple[int, int] | None = None
    for offset in range(days):
        at = now + timedelta(days=offset)
        rows.append(describe(at, previous))
        previous = (rows[-1]["bounced"], rows[-1]["contacted"])

    # Every instant at which the reading can change is some person's timestamp
    # plus the window; between two of them nothing moves, so checking only those
    # finds the exact moment without stepping through time.
    #
    # And it is a *window*, not a state it settles into. Aging out removes clean
    # sends as readily as bounces, so once a quiet day leaves the denominator can
    # shrink faster than the numerator and the rate climbs back over the line.
    # How long the opening lasts depends on how the sends are spread, and it can
    # be short. Reporting only its start would promise a clearance that may have
    # closed before anything looked at it - which is also why the resume job
    # polls in minutes rather than hours.
    #
    # All of it is conditional on nothing being sent. Resuming is what refills
    # the window and keeps it open; that is the point of knowing when to resume.
    blocking_now = rows[0]["state"] == BLOCKS
    clears_at = clear_until = None
    opening: datetime | None = None
    if blocking_now:
        horizon = now + timedelta(days=days)
        # Read *just after* each boundary, not on it. The window keeps a send
        # while `sent_at >= since`, so at exactly `sent_at + 7 days` it is still
        # inside - the boundary is the last instant it counts, not the first it
        # does not. Sampling on the instant counted the very rows that were
        # leaving, and put the crossing six days late on a fixture whose block
        # lifts in twelve hours.
        tick = timedelta(microseconds=1)
        for stamp in sorted({t + span for t in contacted_at + bounced_at}):
            if stamp <= now:
                continue
            if stamp > horizon:
                break
            clear_here = guard_state(*reading(stamp + tick), limits) == CLEAR
            if clear_here and opening is None:
                opening = stamp
            elif not clear_here and opening is not None:
                clear_until = stamp.isoformat(timespec="seconds")
                break
        clears_at = opening.isoformat(timespec="seconds") if opening else None

    return {
        "window_days": window_days,
        "blocking_now": blocking_now,
        "bounced": rows[0]["bounced"],
        "contacted": rows[0]["contacted"],
        "rate": rows[0]["rate"],
        "low": rows[0]["low"],
        "high": rows[0]["high"],
        "clears_at": clears_at,
        #: When it would block again with nothing sent in between. ``None`` means
        #: it stays open to the horizon.
        "clear_until": clear_until,
        "days": rows,
        "margin": _forecast_margin(
            reading(opening + timedelta(microseconds=1)) if opening else None, limits
        ),
    }


def _forecast_margin(at_opening: tuple[int, int] | None, limits: Any) -> dict[str, Any] | None:
    """How much room there is at the moment the block lifts.

    Measured at the clearing instant rather than at whatever the daily row
    happens to read, because those are different numbers - the rows sample once
    a day and the crossing does not wait for them.

    This is the figure a date alone hides, and it decides what happens next. On
    the corpus this was written against the rate crosses back under a 5% line at
    4.65%, and one further bounce puts it over again. Saying so in advance is the
    difference between a second pause reading as the design working and as the
    automation having broken.
    """
    if at_opening is None:
        return None
    bounced, contacted = at_opening
    if not contacted:
        return None

    threshold = limits.sustained_bounce_rate
    after = (bounced + 1) / (contacted + 1)
    # How many clean sends before one more bounce would still sit under the line.
    extra = 0
    while contacted + extra < 100_000 and (bounced + 1) / (contacted + extra + 1) > threshold:
        extra += 1

    return {
        "bounced": bounced,
        "contacted": contacted,
        "rate": round(bounced / contacted, 4),
        "points_under": round(threshold - bounced / contacted, 4),
        "rate_after_one_more_bounce": round(after, 4),
        "one_more_bounce_repauses": after > threshold,
        "clean_sends_for_headroom": extra,
    }


# --- dashboard -------------------------------------------------------------


def recent_replies(session: Session, limit: int = 8) -> list[dict[str, Any]]:
    """What came back, from whom, and when they wrote.

    Read from ``replies`` rather than from recipient status. Status is set only
    for a reply the scanner treated as a person answering, so an automatic one -
    an out-of-office, a company acknowledging an application - was stored with
    its subject and its body and appeared nowhere at all. That is the whole
    reported symptom: a reply arrived, and the screen that exists to show
    replies did not know about it.

    ``received_at`` rather than the last send, too. The old query reported
    ``max(sends.sent_at)`` - the day *we* wrote - so even the replies it could
    show were dated wrong.
    """
    rows = session.execute(
        select(Reply.from_email, Reply.subject, Reply.received_at, Recipient.domain)
        .outerjoin(Recipient, Recipient.id == Reply.recipient_id)
        .order_by(Reply.received_at.desc(), Reply.id.desc())
        .limit(limit)
    ).all()
    return [
        {
            "email": from_email,
            "domain": domain or from_email.rpartition("@")[2],
            "subject": subject,
            "received_at": received_at.isoformat() if received_at else None,
        }
        for from_email, subject, received_at, domain in rows
    ]


def followup_counts(session: Session, now: datetime) -> dict[str, int]:
    """Due today, due this week, still scheduled, sent, and cancelled.

    One pass with conditional sums rather than five ``COUNT(*)`` queries over
    the same table. This is on the dashboard, which polls every fifteen seconds,
    so five statements became five thousand a day for one number each.
    """
    end_of_day = datetime.combine(now.date(), datetime.max.time())
    end_of_week = end_of_day + timedelta(days=7)
    pending = and_(Followup.sent_at.is_(None), Followup.cancelled_at.is_(None))

    def total(condition: Any) -> Any:
        return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)

    row = session.execute(
        select(
            total(and_(pending, Followup.due_at <= end_of_day)),
            total(and_(pending, Followup.due_at <= end_of_week)),
            total(pending),
            total(Followup.sent_at.is_not(None)),
            total(Followup.cancelled_at.is_not(None)),
        )
    ).one()

    keys = ("due_today", "due_this_week", "scheduled", "sent", "cancelled")
    return dict(zip(keys, (int(v) for v in row), strict=True))


def daily_activity(
    session: Session,
    days: int = 30,
    *,
    campaign_id: int | None = None,
    step: int | None = None,
) -> list[dict[str, Any]]:
    """One row per calendar day: sent, bounced, failed, and replies received.

    Every day in the window is present, including the ones with nothing on them.
    Charting only the days that have rows draws a line whose x-axis silently
    skips weekends and pauses, which makes a stalled week look like a busy one.

    Replies are counted on the day of the *send* they answer, not the day they
    arrived: nothing records when a reply landed, and attributing it to the send
    is what makes the two series comparable at all.
    """
    today = date.today()
    start = today - timedelta(days=days - 1)
    start_dt = datetime.combine(start, datetime.min.time())

    # The same narrowing the tables use, so the chart above them cannot show a
    # different campaign from the numbers below.
    narrow = send_filters(campaign_id=campaign_id, step=step)

    rows = session.execute(
        select(func.date(Send.sent_at), Send.status, func.count(Send.id))
        .where(Send.sent_at >= start_dt, *narrow)
        .group_by(func.date(Send.sent_at), Send.status)
    ).all()

    replies = session.execute(
        select(func.date(Send.sent_at), func.count(func.distinct(Send.recipient_id)))
        .join(Recipient, Send.recipient_id == Recipient.id)
        .where(
            Send.sent_at >= start_dt,
            Recipient.status == RecipientStatus.REPLIED.value,
            *narrow,
        )
        .group_by(func.date(Send.sent_at))
    ).all()

    def key(value: Any) -> str:
        # SQLite returns a string from date(); Postgres returns a date object.
        return str(value)[:10]

    tally: dict[str, dict[str, int]] = {}
    for day, status, count in rows:
        tally.setdefault(key(day), {})[str(status)] = int(count)
    reply_by_day = {key(day): int(count) for day, count in replies}

    # Which days stopped because the allowance ran out, rather than because
    # there was nothing left to send. Read from the `cap.reached` events the
    # worker already records once a day - a short day means one thing if the cap
    # was hit and quite another if it was not, and the chart could not tell them
    # apart. Not narrowed by campaign: the cap is a property of the account.
    capped = {
        str(ts)[:10]
        for (ts,) in session.execute(
            select(Event.ts).where(Event.kind == "cap.reached", Event.ts >= start_dt)
        ).all()
    }

    series = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        stamp = day.isoformat()
        counts = tally.get(stamp, {})
        series.append(
            {
                "day": stamp,
                "weekday": day.weekday(),
                "sent": counts.get(SendStatus.SENT.value, 0),
                "bounced": counts.get(SendStatus.BOUNCED.value, 0),
                "failed": counts.get(SendStatus.FAILED.value, 0),
                "replied": reply_by_day.get(stamp, 0),
                "capped": stamp in capped,
            }
        )
    return series


def recipients_by_status(session: Session) -> dict[str, int]:
    """One grouped count of the recipients table.

    Shared, because ``overall_progress`` and ``status_breakdown`` both needed it
    and each ran the identical query - so the dashboard grouped 9,222 rows twice
    on every fifteen-second poll to produce two views of the same numbers.
    """
    return {
        str(status): int(count)
        for status, count in session.execute(
            select(Recipient.status, func.count(Recipient.id)).group_by(Recipient.status)
        ).tuples()
    }


def status_breakdown(
    session: Session, by_status: dict[str, int] | None = None
) -> list[dict[str, Any]]:
    """Every recipient status with a count, largest first - the whole list in one
    picture rather than four separate numbers that do not visibly add up.

    Pass ``by_status`` when the caller already has it; the argument is optional
    so existing callers keep working unchanged.
    """
    counts = by_status if by_status is not None else recipients_by_status(session)
    total = sum(counts.values())
    return [
        {
            "status": status,
            "count": count,
            "share": round(count / total, 4) if total else 0.0,
        }
        for status, count in sorted(counts.items(), key=lambda kv: -kv[1])
    ]


def overall_progress(
    session: Session, by_status: dict[str, int] | None = None
) -> dict[str, int]:
    """How far through the list you are, and what is left.

    ``by_status`` is optional so a caller that also needs
    :func:`status_breakdown` can group the table once and hand the result to
    both, rather than running the same query twice.
    """
    by_status = by_status if by_status is not None else recipients_by_status(session)
    total = sum(by_status.values())
    blocked = by_status.get(RecipientStatus.BLOCKED.value, 0)
    # Blocked addresses are unreachable but they were never written to, and
    # counting them as contacted is a mistake `source_summary` already refuses
    # to make a few hundred lines up: "one means they have heard from me and the
    # other means I decided never to write to them".
    #
    # Folded in here, it made the dashboard's bounce rate disagree with the same
    # rate on Stats - a smaller number over a larger denominator - which is how
    # one product came to show two different bounce rates under one name.
    contacted = sum(
        by_status.get(s, 0) for s in UNREACHABLE if s != RecipientStatus.BLOCKED.value
    )
    triage = int(
        session.execute(
            select(func.count(Recipient.id)).where(
                Recipient.quality.in_(("suspect", "repaired")),
                Recipient.status.notin_(UNREACHABLE),
                Recipient.triage_note == "",
            )
        ).scalar_one()
    )
    return {
        "total": total,
        "contacted": contacted,
        "sent": by_status.get(RecipientStatus.SENT.value, 0),
        "replied": by_status.get(RecipientStatus.REPLIED.value, 0),
        "bounced": by_status.get(RecipientStatus.BOUNCED.value, 0),
        "blocked": blocked,
        # The three partition the list: contacted + blocked + remaining == total.
        # Blocked comes out of what is left as well, because it is work that will
        # never be done rather than work still to do - leaving it in made the
        # "days left at current pace" estimate count addresses that will never
        # be sent to.
        "remaining": total - contacted - blocked,
        "awaiting_triage": triage,
    }


def variant_performance(
    session: Session,
    campaign_id: int | None = None,
    *,
    days: int | None = None,
    step: int | None = None,
) -> list[dict[str, Any]]:
    """Sent and replies per template variant, narrowed the same way as the rest.

    **A reply counted here is a reply to *this message*.** It used to be
    ``Recipient.status == 'replied'``, a current fact about a person rather than
    a record of what they answered - so one reply credited every template that
    person had ever received, initial and both follow-ups together, and a
    four-template campaign reported four replies for one. The docstring here used
    to say attributing it properly was "a different piece of work"; ``Send``
    records the ``Message-ID`` it went out with now, and ``Reply.send_id`` names
    the message, so it is this piece of work.

    That distinction is the whole reason two counts exist in this module and it
    is worth stating once: **"did this company answer" is a fact about a person**
    and belongs to ``Recipient.status`` - the headline reply rate, the funnel and
    ``outcomes_by_kind`` all ask that and are unchanged. **"which message earned
    it" is a fact about a message** and only this join can answer it.

    Automatic replies are excluded. An out-of-office proves the address works and
    nothing about the writing, and a template cannot take credit for one.
    """
    stmt = (
        select(
            Template.name,
            Template.variant,
            func.count(func.distinct(Send.id)),
            func.count(func.distinct(Reply.id)),
        )
        .join(Send, Send.template_id == Template.id)
        .join(
            Reply,
            (Reply.send_id == Send.id) & (Reply.kind != ReplyKind.AUTO.value),
            isouter=True,
        )
        .where(
            Send.status == SendStatus.SENT.value,
            *send_filters(days=days, campaign_id=campaign_id, step=step),
        )
        .group_by(Template.name, Template.variant)
        .order_by(Template.variant)
    )
    # Imported here rather than at module scope for the reason `outcomes_by_kind`
    # documents: `app.sending`'s package __init__ pulls in the worker, which
    # imports this module.
    from app.sending.policy import verdict_distance

    rows = session.execute(stmt).all()

    # One baseline for all of them, taken across every variant together. A
    # variant's own rate on twenty sends is not a baseline - it is the thing
    # being measured, and using it would make a lucky variant look easier to
    # prove than an unlucky one.
    total_sent = sum(sent for _, _, sent, _ in rows)
    total_replied = sum(replied for _, _, _, replied in rows)
    baseline = total_replied / total_sent if total_sent else 0.0

    return [
        {
            "template": name,
            "variant": variant,
            "sent": sent,
            "replied": replied,
            "reply_rate": round(replied / sent, 4) if sent else 0.0,
            # What a verdict would cost, so the panel can say whether one is
            # available rather than implying a winner from five sends.
            **verdict_distance(replied, sent, baseline=baseline),
        }
        for name, variant, sent, replied in rows
    ]


def queued_campaigns(session: Session, limit: int = 5) -> list[dict[str, Any]]:
    """What runs after the current one, and when each starts."""
    rows = list(
        session.execute(
            select(Campaign)
            .where(Campaign.state.in_((CampaignState.QUEUED.value, CampaignState.PAUSED.value)))
            .order_by(Campaign.approved_at, Campaign.id)
            .limit(limit)
        ).scalars()
    )
    if not rows:
        return []

    # One grouped query for every campaign's pending count, rather than calling
    # `campaign_progress` inside the comprehension and issuing 1 + N statements
    # on a list the dashboard rebuilds every fifteen seconds.
    pending = dict(
        session.execute(
            select(QueueEntry.campaign_id, func.count(QueueEntry.id))
            .where(
                QueueEntry.campaign_id.in_([c.id for c in rows]),
                QueueEntry.state == QueueState.PENDING.value,
            )
            .group_by(QueueEntry.campaign_id)
        )
        .tuples()
        .all()
    )

    return [
        {
            "id": campaign.id,
            "name": campaign.name,
            "state": campaign.state,
            "pending": pending.get(campaign.id, 0),
            "starts": (
                campaign.schedule.start_date.isoformat()
                if campaign.schedule and campaign.schedule.start_date
                else None
            ),
            "last_error": campaign.last_error,
        }
        for campaign in rows
    ]


def last_event(
    session: Session, kind: str, *, levels: tuple[str, ...] | None = None
) -> datetime | None:
    """When something last happened - used for "last inbox scan".

    ``levels`` narrows it to the runs that *worked*: a failed inbox scan records
    the same kind at ``high``, and "when did this last succeed" is a different
    question from "when did this last run". The reply scanner asks the first to
    decide how far back to search; the dashboard asks the second, because a job
    that runs and fails is still a job that ran.
    """
    stmt = select(func.max(Event.ts)).where(Event.kind == kind)
    if levels is not None:
        stmt = stmt.where(Event.level.in_(levels))
    return session.execute(stmt).scalar_one_or_none()


def due_followups(session: Session, now: datetime, limit: int = 50) -> list[Followup]:
    stmt = (
        select(Followup)
        .where(
            Followup.due_at <= now,
            Followup.sent_at.is_(None),
            Followup.cancelled_at.is_(None),
        )
        .order_by(Followup.due_at)
        .limit(limit)
    )
    return list(session.execute(stmt).scalars())
