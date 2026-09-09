"""The schema.

Two constraints at the bottom of this file carry the safety guarantees that the
rest of the application depends on and must not be enforced only in Python:

* ``one_send_per_recipient`` - an address can be marked sent exactly once, ever,
  even if two campaigns overlap or a retry races.  This is the promise that
  nobody gets the same application twice.
* ``one_running_campaign`` - only one campaign can be in ``running`` at a time,
  so two campaigns cannot quietly double the day's volume.

Both are Postgres partial unique indexes.  Application logic checks the same
things for a friendly error message; the database is what makes it true.
"""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.extract.validate import public_id


class Base(DeclarativeBase):
    pass


class RecipientStatus(StrEnum):
    NEW = "new"
    QUEUED = "queued"
    SENT = "sent"
    BOUNCED = "bounced"
    REPLIED = "replied"
    BLOCKED = "blocked"


class ReplyKind(StrEnum):
    """What a reply turned out to be.

    ``UNKNOWN`` is a real answer, not a failure to produce one. Precision beats
    recall here: reading a refusal as interest wastes a morning, and reading
    interest as a refusal loses the job. Anything the patterns do not clearly
    match stays unknown *and stays in the work queue*, because the one time this
    went wrong the message was discarded silently and there was no way to argue
    with the decision afterwards.
    """

    UNKNOWN = "unknown"
    INTEREST = "interest"
    REFUSAL = "refusal"
    ON_FILE = "on_file"
    AUTO = "auto"
    OPT_OUT = "opt_out"


class ApplicationStage(StrEnum):
    """How far a conversation with a company got."""

    CONTACTED = "contacted"
    INTERESTED = "interested"
    MEETING = "meeting"
    OFFER = "offer"


class ApplicationOutcome(StrEnum):
    """How it ended, or empty while it is still open.

    Separate from the stage on purpose. Folding them into one enum loses the
    most useful thing this can say - "refused after a meeting" and "refused
    after the first message" become the same value, and the difference between
    them is the whole signal.

    ``ON_FILE`` is an outcome and not a stage, which is the point that took
    knowing the domain. An unsolicited application has no vacancy behind it, so
    "we will keep your CV on file" is the polite form of closure. Treated as
    progress it inflates the numbers into false hope.
    """

    ON_FILE = "on_file"
    REFUSED = "refused"
    SILENT = "silent"
    WITHDRAWN = "withdrawn"
    ACCEPTED = "accepted"


class CampaignState(StrEnum):
    DRAFT = "draft"
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    DONE = "done"
    STOPPED = "stopped"


class SelectionMode(StrEnum):
    INCLUDE_SOURCE = "include_source"
    INCLUDE_FILTER = "include_filter"
    INCLUDE_ONE = "include_one"
    EXCLUDE_ONE = "exclude_one"


class QueueState(StrEnum):
    PENDING = "pending"
    #: Handed to SMTP, outcome not yet known.
    #:
    #: The claim is committed *before* the send, so a process killed mid-delivery
    #: leaves an entry that is visibly in an unknown state rather than one that
    #: still looks pending - which is what made the same person get mailed twice
    #: on the next restart.  A distinct state rather than reusing ``sent``,
    #: because "we handed this to Gmail and never heard back" and "this was
    #: delivered" are different facts and the difference is the whole point.
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"
    SKIPPED = "skipped"


class SendStatus(StrEnum):
    SENT = "sent"
    FAILED = "failed"
    BOUNCED = "bounced"
    SKIPPED = "skipped"


def _now() -> datetime:
    """Local wall-clock time in the configured timezone, as a naive datetime.

    The daily counter keys on ``settings.tz`` while these timestamps used to key
    on whatever the process timezone happened to be. Whenever the two differed,
    the daily cap and the statistics disagreed about which day a send belonged
    to. Both now come from the same source.
    """
    from app.settings import get_settings

    return datetime.now(get_settings().timezone).replace(tzinfo=None)


class Source(Base):
    """One input file, or one legacy JSON import."""

    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    filename: Mapped[str] = mapped_column(String(512), unique=True, index=True)
    sha256: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16))
    duplicate_of: Mapped[str | None] = mapped_column(String(512), default=None)
    extracted_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    counts: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    recipients: Mapped[list[Recipient]] = relationship(back_populates="source")


class Company(Base):
    """The organisation behind one or more addresses.

    ``per_domain_cap`` has always existed, which means the product already knew
    companies were real - it was capping how many people it would write to at
    one of them. It just had no name for the thing it was capping.

    The name comes from ``company_from_domain``, the same function the mail
    merge uses, so what the pipeline calls a company and what the message calls
    it cannot drift apart. It is stored rather than derived on read because it
    is editable: that function is honest about getting roughly a fifth of a
    scraped corpus wrong, and a wrong name should be correctable once.
    """

    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    recipients: Mapped[list[Recipient]] = relationship(back_populates="company")


class Recipient(Base):
    """One address, with where it came from and what we know about it.

    ``raw`` keeps the original damaged string so the triage screen can show what
    was actually in the file next to what we made of it.
    """

    __tablename__ = "recipients"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    #: A name for this address that outlives this database.
    #:
    #: ``id`` above is a sequence number - correct here and meaningless
    #: anywhere else. Re-extract the corpus or restore from a backup and every
    #: row gets a new one, so a reference written down last week points at a
    #: different company today. This is derived from the address, so it does not
    #: move, and it names a recipient in an export or a notification without
    #: carrying their address in a subject line.
    #:
    #: Filled from the row's own ``email`` rather than by each caller: recipients
    #: are created in ingest, in manual import and in a dozen tests, and a value
    #: that has to be remembered at every call site is one that will be missed at
    #: one of them.
    public_id: Mapped[str] = mapped_column(
        String(16),
        unique=True,
        index=True,
        default=lambda ctx: public_id(ctx.get_current_parameters()["email"]),
    )
    source_id: Mapped[int | None] = mapped_column(ForeignKey("sources.id"), index=True)
    #: Nullable because addresses arrive before the company is resolved, and a
    #: consumer address (gmail.com) never gets one.
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"), index=True)
    domain: Mapped[str] = mapped_column(String(255), index=True)
    local_part: Mapped[str] = mapped_column(String(64), index=True)
    quality: Mapped[str] = mapped_column(String(16), index=True)
    status: Mapped[str] = mapped_column(
        String(16), default=RecipientStatus.NEW.value, index=True
    )
    raw: Mapped[str] = mapped_column(Text, default="")
    repair_rule: Mapped[str] = mapped_column(String(255), default="")
    suspect_reason: Mapped[str] = mapped_column(String(64), default="")
    triage_note: Mapped[str] = mapped_column(Text, default="")
    #: What was decided in triage: ``kept`` | ``fixed`` | ``dropped``, empty when
    #: never reviewed.
    #:
    #: The note alone used to carry this, as free prose ("rejected in triage"),
    #: which meant the only way to ask "show me what I dropped" was to pattern
    #: match on a sentence a user can overwrite. A decision the product acts on
    #: belongs in the model, not inside a comment field.
    triage_decision: Mapped[str] = mapped_column(
        String(16), default="", server_default="", index=True
    )
    #: The phrase that caused an automatic opt-out block, so a wrong one is
    #: visible and reversible instead of silently losing a company.
    optout_phrase: Mapped[str] = mapped_column(String(255), default="")
    first_seen: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    #: First file this address was seen in, kept for display.  Membership is in
    #: ``recipient_sources`` - see the note there.
    source: Mapped[Source | None] = relationship(back_populates="recipients")
    company: Mapped[Company | None] = relationship(back_populates="recipients")
    sources: Mapped[list[RecipientSource]] = relationship(
        back_populates="recipient", cascade="all, delete-orphan"
    )

    __table_args__ = (Index("ix_recipients_status_quality", "status", "quality"),)


class RecipientSource(Base):
    """Which files an address appears in.

    A single ``source_id`` on ``Recipient`` was not enough: 51% of this corpus's
    addresses appear in more than one file, so first-wins attribution made
    "select everything in this file" silently return a subset - 88 of
    ``STARTUPSTECH.pdf``'s 103 addresses.  Membership is many-to-many.
    """

    __tablename__ = "recipient_sources"

    recipient_id: Mapped[int] = mapped_column(
        ForeignKey("recipients.id", ondelete="CASCADE"), primary_key=True
    )
    source_id: Mapped[int] = mapped_column(
        ForeignKey("sources.id", ondelete="CASCADE"), primary_key=True
    )
    quality: Mapped[str] = mapped_column(String(16), default="clean")

    recipient: Mapped[Recipient] = relationship(back_populates="sources")
    source: Mapped[Source] = relationship()

    __table_args__ = (Index("ix_recipient_sources_source", "source_id", "quality"),)


class BlocklistEntry(Base):
    """One address or domain that must never be contacted.

    There used to be two mechanisms that did not agree: a ``BLOCKED`` recipient
    status, excluded when a selection was resolved, and ``data/suppression.txt``,
    read only by the worker at the instant of sending. So a blacklisted address
    still looked selectable, still counted toward the selection, still entered
    the queue and still appeared in the list you approved - then vanished
    silently. You approved 400 and mailed 380.

    This table is now the single source of truth. Adding an entry marks matching
    recipients ``BLOCKED``, which the existing selection filter already honours,
    so the exclusion is visible everywhere rather than only at the last moment.
    """

    __tablename__ = "blocklist"

    id: Mapped[int] = mapped_column(primary_key=True)
    #: An address (``rh@x.tn``) or a bare domain (``competitor.com``).
    pattern: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(8))  # email | domain
    reason: Mapped[str] = mapped_column(String(255), default="")
    #: manual | optout | bounce | imported
    source: Mapped[str] = mapped_column(String(16), default="manual", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class Template(Base):
    __tablename__ = "templates"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    variant: Mapped[str] = mapped_column(String(16), default="a")
    subject: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    step: Mapped[int] = mapped_column(Integer, default=0)  # 0 = initial, 1..n = follow-ups
    active: Mapped[bool] = mapped_column(Boolean, default=True)

    # --- proof it was read on a real device --------------------------------
    # Rendering validates that a template *can* render; it says nothing about
    # whether the result reads well, keeps its line breaks, or attaches the CV.
    # Follow-ups were worse off than the initial mail: the campaign preview only
    # ever rendered step 0, so steps 1 and 2 went out having been seen by nobody.
    #
    # A live campaign now requires every template it will use to have been sent
    # to you and then approved.
    test_sent_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    test_sent_to: Mapped[str] = mapped_column(String(320), default="", server_default="")
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    #: Hash of the subject and body at the moment of approval. Approval is of
    #: specific words, not of a row, so any later edit revokes it automatically
    #: rather than leaving a tick against text you never saw.
    approved_hash: Mapped[str] = mapped_column(String(64), default="", server_default="")


class Campaign(Base):
    __tablename__ = "campaigns"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    template_id: Mapped[int | None] = mapped_column(ForeignKey("templates.id"))
    state: Mapped[str] = mapped_column(String(16), default=CampaignState.DRAFT.value, index=True)
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)
    #: Rotate through every active initial template instead of using just one,
    #: so reply rates can be compared per variant.
    ab_test: Mapped[bool] = mapped_column(Boolean, default=False)
    previewed_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    #: Cleared whenever the selection or schedule changes, so a campaign cannot
    #: be approved against a queue built before the last edit.
    queue_built_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    last_error: Mapped[str] = mapped_column(Text, default="")

    template: Mapped[Template | None] = relationship()
    schedule: Mapped[CampaignSchedule | None] = relationship(
        back_populates="campaign", uselist=False, cascade="all, delete-orphan"
    )
    selections: Mapped[list[CampaignSelection]] = relationship(
        back_populates="campaign", cascade="all, delete-orphan"
    )
    queue: Mapped[list[QueueEntry]] = relationship(
        back_populates="campaign", cascade="all, delete-orphan"
    )

    __table_args__ = (
        # Exactly one campaign may hold the "running" state at any moment.
        Index(
            "one_running_campaign",
            "state",
            unique=True,
            postgresql_where=(state == CampaignState.RUNNING.value),
            sqlite_where=(state == CampaignState.RUNNING.value),
        ),
    )


class CampaignSelection(Base):
    """A selection records *intent*, not a flattened address list.

    Storing "every clean address in this file, minus these three" rather than the
    resulting 400 ids means a campaign can be cloned and re-materialised after a
    re-scrape without the picks going stale.
    """

    __tablename__ = "campaign_selections"

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    mode: Mapped[str] = mapped_column(String(24))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    campaign: Mapped[Campaign] = relationship(back_populates="selections")


class CampaignSchedule(Base):
    __tablename__ = "campaign_schedules"

    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), primary_key=True
    )
    daily_quota: Mapped[int] = mapped_column(Integer, default=50)
    window_start: Mapped[str] = mapped_column(String(5), default="09:00")
    window_end: Mapped[str] = mapped_column(String(5), default="17:00")
    weekdays: Mapped[str] = mapped_column(String(32), default="mon,tue,wed,thu,fri")
    delay_seconds: Mapped[int] = mapped_column(Integer, default=90)
    jitter: Mapped[float] = mapped_column(default=0.3)
    batch_size: Mapped[int] = mapped_column(Integer, default=5)
    batch_pause_minutes: Mapped[int] = mapped_column(Integer, default=15)
    per_domain_cap: Mapped[int] = mapped_column(Integer, default=2)
    start_date: Mapped[date | None] = mapped_column(Date, default=None)
    timezone: Mapped[str] = mapped_column(String(64), default="Africa/Tunis")

    campaign: Mapped[Campaign] = relationship(back_populates="schedule")

    __table_args__ = (
        CheckConstraint("daily_quota >= 1", name="quota_positive"),
        CheckConstraint("delay_seconds >= 30", name="delay_floor"),
        CheckConstraint("batch_size >= 1", name="batch_positive"),
    )


class QueueEntry(Base):
    """The materialised send list: exactly who this campaign will mail, in order.

    Built and shown for review before a campaign is approved, so there is never a
    gap between what you agreed to and what goes out.
    """

    __tablename__ = "queue"

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    recipient_id: Mapped[int] = mapped_column(ForeignKey("recipients.id"), index=True)
    #: Assigned round-robin at materialisation so A/B variants can be compared.
    template_id: Mapped[int | None] = mapped_column(ForeignKey("templates.id"), default=None)
    position: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16), default=QueueState.PENDING.value, index=True)
    note: Mapped[str] = mapped_column(String(255), default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    campaign: Mapped[Campaign] = relationship(back_populates="queue")
    recipient: Mapped[Recipient] = relationship()

    __table_args__ = (
        UniqueConstraint(
            "campaign_id", "recipient_id", name="one_entry_per_recipient_per_campaign"
        ),
        Index("ix_queue_campaign_state_position", "campaign_id", "state", "position"),
    )


class Send(Base):
    __tablename__ = "sends"

    id: Mapped[int] = mapped_column(primary_key=True)
    recipient_id: Mapped[int] = mapped_column(ForeignKey("recipients.id"), index=True)
    campaign_id: Mapped[int | None] = mapped_column(ForeignKey("campaigns.id"), index=True)
    # Indexed like its siblings: `variant_performance` and the CSV export both
    # join on it, and `variant_performance` runs on every dashboard poll.
    template_id: Mapped[int | None] = mapped_column(ForeignKey("templates.id"), index=True)
    step: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), index=True)
    smtp_response: Mapped[str] = mapped_column(Text, default="")
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)
    #: The ``Message-ID`` this message went out with.
    #:
    #: Kept so a reply can name the message it answers. ``Reply.in_reply_to`` was
    #: recorded from the first day the replies table existed and matched against
    #: nothing, because the id we sent was generated inside ``build_message`` and
    #: discarded - so a reply was attributed to the recipient's most recent send,
    #: which credits the follow-up for an answer to the initial message.
    #:
    #: It also makes threading possible: a follow-up that carries this in
    #: ``In-Reply-To`` groups with the message it follows, which is what the
    #: ``Re:`` in those subjects has been claiming all along.
    #:
    #: Empty on a row that never reached SMTP, and not unique for that reason.
    message_id: Mapped[str] = mapped_column(String(998), default="", index=True)
    #: Why this one bounced: ``no_mailbox``, ``no_domain``, ``mailbox_full``,
    #: ``blocked`` or ``unknown``. Empty on everything that did not bounce.
    #:
    #: The rate was measured to four decimal places and the *reason* was not
    #: recorded at all - every bounced row carried the same placeholder string -
    #: so a bounce rate made of guessed addresses and one made of a blocked
    #: sender read identically. They call for opposite responses: clean the list,
    #: or stop sending.
    bounce_reason: Mapped[str] = mapped_column(String(16), default="", index=True)

    recipient: Mapped[Recipient] = relationship()

    __table_args__ = (
        # The duplicate-send guarantee.  Not "the UI will not let you" - the
        # database will not let you.
        # Uniqueness is per *send*, not per recipient.  A follow-up is a second
        # legitimate message to the same person, and keying this on recipient
        # alone made every follow-up raise IntegrityError after the mail had
        # already gone out - which rolled back `sent_at` and re-sent it on the
        # next tick, forever.  `step` distinguishes them: 0 initial, 1..n
        # follow-ups.
        Index(
            "one_send_per_recipient_step",
            "recipient_id",
            "step",
            unique=True,
            postgresql_where=(status == SendStatus.SENT.value),
            sqlite_where=(status == SendStatus.SENT.value),
        ),
    )


class Reply(Base):
    """What a company actually said back.

    Until now a reply set ``Recipient.status`` and wrote one event reading
    "Reply from {address} - check your inbox", which is the product handing the
    job back to Gmail at the exact moment it gets interesting. Nothing recorded
    what was said, so nothing could tell a refusal from an invitation, and a
    misclassification left no trace to argue with.

    The body is kept because the classifier needs it and because answering well
    a week later needs it. ``message_id`` is unique so re-reading the mailbox -
    which happens every fifteen minutes - recognises a reply it has already
    stored instead of filing it twice.
    """

    __tablename__ = "replies"

    id: Mapped[int] = mapped_column(primary_key=True)
    #: Nullable: a reply can arrive from an address that is in nobody's list -
    #: forwarded internally, or sent from a personal account. Those are kept and
    #: surfaced rather than dropped, because dropping one is the failure that
    #: already happened.
    recipient_id: Mapped[int | None] = mapped_column(ForeignKey("recipients.id"), index=True)
    send_id: Mapped[int | None] = mapped_column(ForeignKey("sends.id"), index=True)
    from_email: Mapped[str] = mapped_column(String(320), index=True)
    message_id: Mapped[str] = mapped_column(String(998), unique=True, index=True)
    in_reply_to: Mapped[str] = mapped_column(String(998), default="")
    #: How ``send_id`` was resolved: ``in_reply_to``, ``references`` or
    #: ``recent``. The first two are exact - the reply names the message. The
    #: third is the old guess, kept as a fallback and labelled as one, so a
    #: per-template figure can say how much of it is inference. Empty on rows
    #: written before sends recorded their ``Message-ID``, which is honest: they
    #: were matched by recency and there is no way to know better now.
    matched_by: Mapped[str] = mapped_column(String(16), default="")
    subject: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    kind: Mapped[str] = mapped_column(
        String(16), default=ReplyKind.UNKNOWN.value, index=True
    )
    #: The phrase that decided it, kept for the same reason ``optout_phrase`` is
    #: kept: a verdict you cannot see the reason for is one you cannot overrule.
    kind_reason: Mapped[str] = mapped_column(String(255), default="")
    received_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)
    #: Cleared when the reply has been dealt with, so the work queue empties.
    handled_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)

    recipient: Mapped[Recipient | None] = relationship()


class Application(Base):
    """One conversation with one company.

    Not one per address: writing to ``rh@`` and ``contact@`` at the same firm is
    one application, and treating it as two is how a careful sender starts
    looking like a mass mailer.

    ``stage`` and ``outcome`` are deliberately separate columns - see
    :class:`ApplicationOutcome`.

    There is no ``campaign_id``. A second campaign touching the same company
    does not open a second application, so the campaign is a fact about the
    messages, not about the conversation, and it is reached through them.
    """

    __tablename__ = "applications"

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id"), unique=True, index=True
    )
    stage: Mapped[str] = mapped_column(
        String(16), default=ApplicationStage.CONTACTED.value, index=True
    )
    #: Empty while the conversation is open.
    outcome: Mapped[str] = mapped_column(String(16), default="", index=True)
    #: ``inferred`` | ``manual``. A pipeline whose stages are typed by hand goes
    #: stale and then lies; this is what lets us check later whether inference
    #: actually carried it.
    stage_source: Mapped[str] = mapped_column(String(8), default="inferred")
    opened_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)
    #: Drives the silence sweep. Touched by a send, a reply, or a decision.
    last_activity_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    notes: Mapped[str] = mapped_column(Text, default="")

    company: Mapped[Company] = relationship()


class StageChange(Base):
    """Every move an application made, and who moved it.

    Only stage changes get rows. The full history of a conversation is the sends
    and the replies, which are already stored - copying them here would be a
    third account of the same events, free to disagree with the other two.
    """

    __tablename__ = "stage_changes"

    id: Mapped[int] = mapped_column(primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("applications.id"), index=True)
    from_stage: Mapped[str] = mapped_column(String(16), default="")
    to_stage: Mapped[str] = mapped_column(String(16))
    outcome: Mapped[str] = mapped_column(String(16), default="")
    source: Mapped[str] = mapped_column(String(8), default="inferred")
    reason: Mapped[str] = mapped_column(String(255), default="")
    reply_id: Mapped[int | None] = mapped_column(ForeignKey("replies.id"), index=True)
    changed_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)


class Followup(Base):
    __tablename__ = "followups"

    id: Mapped[int] = mapped_column(primary_key=True)
    recipient_id: Mapped[int] = mapped_column(ForeignKey("recipients.id"), index=True)
    campaign_id: Mapped[int | None] = mapped_column(ForeignKey("campaigns.id"))
    step: Mapped[int] = mapped_column(Integer)
    due_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    cancel_reason: Mapped[str] = mapped_column(String(64), default="")
    #: Incremented and committed *before* the SMTP call, so a crash between
    #: delivery and bookkeeping costs at most one follow-up rather than causing
    #: an endless re-send.
    attempts: Mapped[int] = mapped_column(Integer, default=0)

    recipient: Mapped[Recipient] = relationship()

    __table_args__ = (UniqueConstraint("recipient_id", "step", name="one_followup_per_step"),)


class DailyCounter(Base):
    """Sends per local calendar day, the unit the cap and the warm-up act on."""

    __tablename__ = "daily_counter"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0)


class DomainCheck(Base):
    """Whether a domain can receive mail at all.

    Addresses were validated for syntax and for a plausible TLD, and nothing
    asked the one question that decides whether a message can arrive. A dead
    domain was therefore discovered by bouncing - the most expensive way to find
    out, because the bounce is the part that costs sender reputation. Three of
    the first eight bounces on this corpus were domains with no MX record at
    all, one of them a typo of a domain that is perfectly alive.

    Kept per domain rather than per address: 9,222 addresses share 4,306
    domains, and deliverability is a fact about the domain.

    Its own table rather than a column on :class:`Company`, because these are
    different things with different lifecycles - a company is an organisation
    you are applying to, and most of these domains you will never write to.

    ``has_mx`` is deliberately nullable, and null is not "dead". A timeout, a
    SERVFAIL or a missing resolver all mean *unknown*, and unknown always sends:
    a DNS problem at our end must never quietly stop a campaign.
    """

    __tablename__ = "domain_checks"

    id: Mapped[int] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    #: True has MX, False has none, NULL not known.
    has_mx: Mapped[bool | None] = mapped_column(Boolean, index=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)
    #: Why a lookup produced nothing, kept so an unknown is arguable rather than
    #: silent - the same reason a discarded reply keeps its phrase.
    error: Mapped[str] = mapped_column(String(255), default="")


class Event(Base):
    """Audit trail.  The UI activity feed, the stats screen and the WhatsApp
    notifier all read from this one table."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)
    level: Mapped[str] = mapped_column(String(16), default="info", index=True)
    kind: Mapped[str] = mapped_column(String(64), index=True)
    message: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    #: True once the alert has actually been delivered - not once it has been
    #: handed to the dispatcher. The two used to be the same thing, so a send
    #: that failed marked the event notified anyway and nothing ever retried it.
    notified: Mapped[bool] = mapped_column(Boolean, default=False)
    #: Failed delivery attempts. Past ``MAX_NOTIFY_ATTEMPTS`` the event stops
    #: being retried, and ``notified is False and notify_attempts >= max`` is
    #: what "could not be delivered" means - a state worth being able to ask
    #: about, which overloading ``notified`` would have hidden.
    notify_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
