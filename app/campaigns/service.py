"""Campaign lifecycle.

    draft ──approve──► queued ──worker──► running ──► done
      ▲                   │                  │
      └───── stop ────────┴──── pause ◄──────┘

The gates on ``approve`` are the guard rails.  They live here rather than in the
route handler so the CLI cannot bypass what the web UI enforces.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.campaigns import summary
from app.campaigns.materialize import mark_queued, materialize, release_queued
from app.campaigns.schedule import ScheduleError, ScheduleRequest, plan_schedule
from app.db.models import (
    Campaign,
    CampaignSchedule,
    CampaignSelection,
    CampaignState,
    SelectionMode,
    Send,
    Template,
)
from app.db.repositories import (
    campaign_outcome,
    campaign_progress,
    record_event,
    running_campaign,
    sending_days_before,
)
from app.extract import manual
from app.extract.build import SourceResult
from app.sending.templates import approval_state, followup_template
from app.settings import Settings


class CampaignError(RuntimeError):
    """A lifecycle transition that is not allowed."""


@dataclass(slots=True)
class SchedulePreview:
    """The plan a schedule produces, in words and in numbers."""

    summary: str
    days_needed: int
    first_send: str
    last_send: str
    minutes_needed: int
    window_minutes: int
    warnings: list[str]
    per_day: list[dict[str, object]]
    #: Offers the schedule form can act on. Defaulted so the many places that
    #: build a preview positionally keep working unchanged.
    suggestions: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "summary": self.summary,
            "days_needed": self.days_needed,
            "first_send": self.first_send,
            "last_send": self.last_send,
            "minutes_needed": self.minutes_needed,
            "window_minutes": self.window_minutes,
            "warnings": self.warnings,
            "suggestions": self.suggestions,
            "per_day": self.per_day,
        }


@dataclass(slots=True)
class ApprovalCheck:
    """Everything standing between a draft and a live campaign."""

    problems: list[str]
    warnings: list[str]
    total: int
    requires_confirmation: bool
    confirmation_token: str

    @property
    def ok(self) -> bool:
        return not self.problems


def create_campaign(session: Session, name: str, template_id: int | None = None) -> Campaign:
    campaign = Campaign(name=name.strip() or "Untitled campaign", template_id=template_id)
    session.add(campaign)
    session.flush()
    record_event(session, "campaign.created", f"Campaign #{campaign.id} '{campaign.name}' created")
    return campaign


def clone_campaign(session: Session, campaign: Campaign, name: str = "") -> Campaign:
    """Copy a campaign's selection, schedule and settings into a fresh draft.

    A stopped or finished campaign cannot be edited - `_assert_editable` requires
    a draft - so without this the documented advice to "stop it and clone it into
    a new draft" was impossible to follow and the campaign was simply dead.

    Selections are copied as *intent*, so the clone re-resolves against current
    data: anything contacted in the meantime drops out by itself.
    """
    clone = Campaign(
        name=name.strip() or f"{campaign.name} (copy)",
        template_id=campaign.template_id,
        dry_run=campaign.dry_run,
        ab_test=campaign.ab_test,
    )
    session.add(clone)
    session.flush()

    for selection in campaign.selections:
        session.add(
            CampaignSelection(
                campaign_id=clone.id, mode=selection.mode, payload=dict(selection.payload or {})
            )
        )

    if campaign.schedule is not None:
        source = campaign.schedule
        clone.schedule = CampaignSchedule(
            campaign_id=clone.id,
            daily_quota=source.daily_quota,
            window_start=source.window_start,
            window_end=source.window_end,
            weekdays=source.weekdays,
            delay_seconds=source.delay_seconds,
            jitter=source.jitter,
            batch_size=source.batch_size,
            batch_pause_minutes=source.batch_pause_minutes,
            per_domain_cap=source.per_domain_cap,
            # Copied like every other schedule field.  Left out, a campaign held
            # back to start next Monday began the moment its clone was approved -
            # silently, since the clone reported success and the plan preview
            # simply showed today.  Cloning is the documented way to re-run a
            # stopped campaign, so this sat on the normal path.
            start_date=source.start_date,
            timezone=source.timezone,
        )

    record_event(
        session,
        "campaign.cloned",
        f"Campaign #{clone.id} '{clone.name}' cloned from #{campaign.id}",
        payload={"campaign_id": clone.id, "cloned_from": campaign.id},
    )
    session.flush()
    return clone


def get_campaign(session: Session, campaign_id: int) -> Campaign:
    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        raise CampaignError(f"campaign {campaign_id} not found")
    return campaign


#: States in which a campaign's recipients, message and schedule may be changed.
#:
#: ``paused`` belongs here and used to be excluded, which made the answer to "it
#: is sending in the wrong hours" *stop it and clone it* - abandoning the
#: campaign that holds the send progress.  A paused campaign is genuinely inert:
#: the worker's ``_current_campaign`` looks only at ``running`` then ``queued``,
#: so nothing can go out while it is edited.  ``queued`` is deliberately not
#: here, because the worker can claim it on any tick.
EDITABLE_STATES = (CampaignState.DRAFT.value, CampaignState.PAUSED.value)


def _assert_editable(campaign: Campaign) -> None:
    if campaign.state in EDITABLE_STATES:
        return
    # Running and queued can both be paused, and pausing is now the way to edit
    # them - so say that rather than sending you to clone, which loses the send
    # progress.  Only a campaign that has ended has nothing but cloning left.
    if campaign.state in (CampaignState.RUNNING.value, CampaignState.QUEUED.value):
        raise CampaignError(
            f"campaign #{campaign.id} is {campaign.state}. Pause it first - a paused "
            "campaign can be edited in full and then resumed."
        )
    raise CampaignError(
        f"campaign #{campaign.id} is {campaign.state} and cannot be edited. "
        "Clone it into a new draft."
    )


def update_campaign(
    session: Session,
    campaign: Campaign,
    *,
    name: str | None = None,
    template_id: int | None = None,
    dry_run: bool | None = None,
    ab_test: bool | None = None,
) -> Campaign:
    """Edit a draft's name, template and flags.

    These four were write-once: set in the create call and unreachable after it,
    so a campaign named wrongly, or with A/B ticked by mistake, was permanent.
    The one exception had grown in the wrong place - ``POST /preview`` assigned
    ``template_id`` as a side effect, because changing it had to go *somewhere*.

    Changing the template or the A/B flag clears both gates, exactly as
    ``add_selection`` does: each changes what would be sent, so a preview taken
    before it no longer shows the truth, and a queue built before it may carry
    the wrong template on every row.
    """
    _assert_editable(campaign)

    if name is not None:
        cleaned = name.strip()
        if not cleaned:
            raise CampaignError("a campaign needs a name")
        campaign.name = cleaned

    if template_id is not None and template_id != campaign.template_id:
        if session.get(Template, template_id) is None:
            raise CampaignError(f"template {template_id} not found")
        campaign.template_id = template_id
        campaign.previewed_at = None
        campaign.queue_built_at = None

    if dry_run is not None:
        campaign.dry_run = dry_run

    if ab_test is not None and ab_test != campaign.ab_test:
        campaign.ab_test = ab_test
        # Rotation changes which templates the queue stamps onto its rows, and
        # which ones the approval gate demands.  Both gates reopen.
        campaign.previewed_at = None
        campaign.queue_built_at = None

    record_event(session, "campaign.updated", f"Campaign #{campaign.id} '{campaign.name}' edited")
    session.flush()
    return campaign


def delete_campaign(session: Session, campaign: Campaign) -> str:
    """Remove a draft that never sent anything.

    Refused once a single message has gone out, for the reason the send log
    exists: it answers "who has already heard from me", and the de-duplication
    that keeps a company from being mailed twice reads it.  Deleting a campaign
    that sent would either orphan those rows or destroy that answer.

    Stopping is the operation for a campaign that has run.  This is for the
    mistake you made thirty seconds ago.
    """
    if campaign.state != CampaignState.DRAFT.value:
        raise CampaignError(
            f"campaign #{campaign.id} is {campaign.state}, not a draft. Stop it instead - "
            "a campaign that has run is part of the record."
        )
    sent = session.execute(
        select(func.count(Send.id)).where(Send.campaign_id == campaign.id)
    ).scalar_one()
    if sent:
        raise CampaignError(
            f"campaign #{campaign.id} has sent {sent} message(s), so deleting it would break "
            "the send log that stops anyone being contacted twice."
        )

    # Before the delete, while the queue rows it reads still exist: otherwise
    # every address this draft had reserved stays `queued` for ever and no future
    # campaign can select it.  The queue, selections and schedule themselves go
    # with the campaign - all three cascade.
    release_queued(session, campaign.id)

    name = campaign.name
    campaign_id = campaign.id
    session.delete(campaign)
    record_event(session, "campaign.deleted", f"Campaign #{campaign_id} '{name}' deleted")
    session.flush()
    return name


def add_selection(
    session: Session, campaign: Campaign, mode: SelectionMode, payload: dict[str, object]
) -> CampaignSelection:
    _assert_editable(campaign)
    selection = CampaignSelection(campaign_id=campaign.id, mode=mode.value, payload=payload)
    session.add(selection)
    # A changed selection invalidates both gates.  Without clearing the queue
    # stamp you could build a queue of 72, add another 500 addresses, preview,
    # approve - and send the original 72 with no indication anything was lost.
    campaign.previewed_at = None
    campaign.queue_built_at = None
    session.flush()
    return selection


@dataclass(slots=True)
class AddOutcome:
    """What happened when addresses were added to a campaign.

    Every step is reported because several of them change state: the campaign
    may have been paused, its send list rebuilt, and it may or may not have
    started again. A campaign left silently paused is the worst outcome this
    can produce, so the fields that say so are not optional.
    """

    added: dict[str, object]
    selection: dict[str, object]
    queued: int = 0
    paused: bool = False
    resumed: bool = False
    #: Why the resume was refused, if it was. Empty when nothing was paused.
    blocked_by: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            **self.added,
            "selection": self.selection,
            "queued": self.queued,
            "paused": self.paused,
            "resumed": self.resumed,
            "blocked_by": self.blocked_by,
        }


def add_addresses(
    session: Session,
    campaign: Campaign,
    found: SourceResult,
    settings: Settings,
) -> AddOutcome:
    """Store hand-added addresses and attach them to ``campaign``.

    A running campaign is paused for the edit and started again afterwards.
    That is safe rather than clever: ``Worker._current_campaign`` asks for a
    ``running`` campaign and then promotes a ``queued`` one, and a paused
    campaign is neither, so nothing can go out in the middle of this.

    The whole sequence is here rather than in the route so the ordering is in
    one place. It has to be exactly this, and each step is load-bearing:

    * ``add_selection`` clears ``queue_built_at``, and it is genuinely stale -
      the send list does not contain the new addresses yet - so the queue is
      rebuilt before anything tries to resume.
    * ``add_selection`` also clears ``previewed_at``, and ``resume`` refuses
      without it. But that gate means *you have read the message that will go
      out*, and adding recipients does not change the message - only a template
      or A/B change does, and those still clear it. So the stamp is carried
      across rather than faked by generating a preview nobody looked at.
    """
    was_sending = campaign.state in (CampaignState.RUNNING.value, CampaignState.QUEUED.value)
    # Checked before anything is written. `add_selection` would refuse a
    # finished campaign on its own, but only after the addresses had been
    # stored and - worse - after a running campaign had been paused for an edit
    # that was never going to land.
    if not (campaign.state in EDITABLE_STATES or was_sending):
        _assert_editable(campaign)

    previewed_at = campaign.previewed_at
    outcome = AddOutcome(added={}, selection={})

    if was_sending:
        pause(session, campaign)
        outcome.paused = True

    report = manual.add(session, found)
    outcome.added = report.as_dict()
    if not report.added:
        # Nothing usable was found, so there is nothing to attach and no reason
        # to have disturbed the campaign. Put it back exactly as it was.
        if outcome.paused:
            _restart(session, campaign, previewed_at, settings, outcome)
        return outcome

    # Adding the same batch twice - the same file re-uploaded after a
    # correction, the same list pasted again - lands on one source, so a second
    # selection naming it would be a duplicate line saying nothing new.
    already = any(
        s.mode == SelectionMode.INCLUDE_SOURCE.value
        and (s.payload or {}).get("source") == report.source
        for s in campaign.selections
    )
    if not already:
        add_selection(
            session,
            campaign,
            SelectionMode.INCLUDE_SOURCE,
            # Typed by hand, so treated as chosen by name: the per-company cap
            # and the suspect rule both stand aside. See `_cap_per_domain`.
            {"source": report.source, "picked": True},
        )
    # Reading `campaign.selections` above loaded the collection, and
    # `add_selection` adds through the session rather than through the
    # relationship - so without this the new selection is invisible to
    # `resolve_selection`, which walks the same collection. The queue then gets
    # rebuilt from the old list and the addresses you just typed are nowhere.
    session.expire(campaign, ["selections"])
    campaign.previewed_at = previewed_at

    built = build_queue(session, campaign, settings)
    queued = built["queued"]
    outcome.queued = queued if isinstance(queued, int) else 0
    outcome.selection = {k: v for k, v in built.items() if k != "queued"}

    if outcome.paused:
        _restart(session, campaign, previewed_at, settings, outcome)
    return outcome


def _restart(
    session: Session,
    campaign: Campaign,
    previewed_at: datetime | None,
    settings: Settings,
    outcome: AddOutcome,
) -> None:
    """Start a campaign this function paused, or say why it could not.

    Swallowing the refusal would leave a campaign stopped with nothing on screen
    to explain it - which is worse than the edit failing outright, because
    sending simply stops and everything still looks fine.
    """
    campaign.previewed_at = previewed_at
    try:
        resume(session, campaign, settings)
        outcome.resumed = True
    except CampaignError as exc:
        outcome.blocked_by = [part.strip() for part in str(exc).split(";") if part.strip()]


def clear_selections(session: Session, campaign: Campaign) -> None:
    _assert_editable(campaign)
    for selection in list(campaign.selections):
        session.delete(selection)
    campaign.previewed_at = None
    campaign.queue_built_at = None
    session.flush()


def set_schedule(
    session: Session,
    campaign: Campaign,
    request: ScheduleRequest,
    settings: Settings,
    total_recipients: int,
) -> SchedulePreview:
    """Validate a schedule and store it, returning the plan preview."""
    _assert_editable(campaign)
    plan = plan_schedule(
        request,
        total_recipients,
        settings.daily_cap,
        warmup_enabled=settings.warmup_enabled,
        # How far up the warm-up ladder the account already is. Without this the
        # preview always started again at rung 0, so after a week of sending it
        # promised "10 on the first day" while the worker - which reads the same
        # figure from the real send history - was already clearing the full
        # quota. The plan and the sender have to agree about the same account.
        days_already_sending=sending_days_before(session, date.today()),
    )

    # Assigned through the relationship, not just the foreign key: an object
    # added by id alone leaves campaign.schedule stale for the rest of this
    # session, and check_approval would then report "no schedule set".
    schedule = campaign.schedule
    if schedule is None:
        schedule = CampaignSchedule(campaign_id=campaign.id)
        campaign.schedule = schedule
    # Read before it is overwritten. Of everything in a schedule, this is the
    # only field that decides *who* is selected rather than *when* they are
    # mailed - `build_queue` passes it to `materialize` and nothing else here
    # reaches the selection at all.
    previous_cap = (
        campaign.schedule.per_domain_cap
        if campaign.schedule is not None and campaign.schedule.per_domain_cap is not None
        else settings.max_per_domain_per_campaign
    )
    schedule.daily_quota = request.daily_quota
    schedule.window_start = request.window_start
    schedule.window_end = request.window_end
    schedule.weekdays = request.weekdays
    schedule.delay_seconds = request.delay_seconds
    schedule.jitter = request.jitter
    schedule.batch_size = request.batch_size
    schedule.batch_pause_minutes = request.batch_pause_minutes
    schedule.per_domain_cap = request.per_domain_cap
    schedule.start_date = request.start_date
    schedule.timezone = request.timezone
    session.add(schedule)
    # Only when the cap actually moved.
    #
    # This used to clear the stamp on every save, which made the four numbered
    # steps on the campaign screen unfinishable in their own order: step 1 built
    # the send list, step 3 threw it away, and step 4 answered "the selection
    # changed since the send list was built - rebuild it" for a selection that
    # had not changed. The only way through was to go back and rebuild after
    # scheduling, which nothing said.
    #
    # Quota, window, weekdays, delay, batch size, pause, start date and timezone
    # all change *when* a message goes out. None of them changes who is in the
    # list, so none of them can make the list stale.
    if request.per_domain_cap != previous_cap:
        campaign.queue_built_at = None
    session.flush()

    return SchedulePreview(
        summary=plan.summary(total_recipients),
        days_needed=plan.days_needed,
        first_send=plan.first_send.isoformat(),
        last_send=plan.last_send.isoformat(),
        minutes_needed=plan.minutes_needed,
        window_minutes=plan.window_minutes,
        warnings=plan.warnings,
        suggestions=plan.suggestions,
        per_day=plan.per_day[:30],
    )


def build_queue(
    session: Session,
    campaign: Campaign,
    settings: Settings,
    *,
    include_suspect: bool | None = None,
    one_per_domain: bool | None = None,
) -> dict[str, object]:
    _assert_editable(campaign)
    cap = campaign.schedule.per_domain_cap if campaign.schedule else (
        settings.max_per_domain_per_campaign
    )
    queued, summary = materialize(
        session,
        campaign,
        include_suspect=(
            settings.include_suspect_by_default if include_suspect is None else include_suspect
        ),
        per_domain_cap=cap,
        one_per_domain=(
            settings.one_email_per_domain if one_per_domain is None else one_per_domain
        ),
    )
    campaign.queue_built_at = datetime.now()
    session.flush()
    return {"queued": queued, **summary.as_dict()}


def templates_in_play(
    session: Session, campaign: Campaign, settings: Settings
) -> list[Template]:
    """Every template this campaign can actually send, follow-ups included.

    Follow-ups are the reason this is a function rather than a single column
    lookup: they are chosen at send time by ``followup_template(step)``, days
    after approval, so a campaign's real message set is wider than the one
    template pinned to it - and wider still under A/B, where every active initial
    variant takes a turn.
    """
    templates: dict[int, Template] = {}

    if campaign.ab_test:
        for template in session.execute(
            select(Template).where(Template.step == 0, Template.active.is_(True))
        ).scalars():
            templates[template.id] = template
    elif campaign.template_id is not None:
        pinned = session.get(Template, campaign.template_id)
        if pinned is not None:
            templates[pinned.id] = pinned

    if settings.followup_enabled:
        for step in range(1, len(settings.followup_offsets()) + 1):
            # The worker's own lookup, not a second copy of the query. With
            # several active templates at one step, a duplicated unordered query
            # could approve one message and send another.
            follow = followup_template(session, step)
            if follow is not None:
                templates[follow.id] = follow

    return sorted(templates.values(), key=lambda t: (t.step, t.variant, t.id))


def unapproved_templates(
    session: Session, campaign: Campaign, settings: Settings
) -> list[str]:
    """One problem line per template that has not been read and approved."""
    problems: list[str] = []
    for template in templates_in_play(session, campaign, settings):
        state = approval_state(template)
        if state == "approved":
            continue
        where = f"follow-up {template.step}" if template.step else "initial message"
        if state == "stale":
            problems.append(
                f"template '{template.name}' ({where}) was edited after it was "
                "approved - send it to yourself again and re-approve it"
            )
        elif state == "tested":
            problems.append(
                f"template '{template.name}' ({where}) was sent to you but not "
                "approved - read it and approve it on the Message tab"
            )
        else:
            problems.append(
                f"template '{template.name}' ({where}) has never been sent to you - "
                "test it on the Message tab before it goes to a stranger"
            )
    return problems


def _gate_problems(
    session: Session, campaign: Campaign, settings: Settings, total: int
) -> tuple[list[str], list[str]]:
    """Every safety gate except the state check, as ``(problems, warnings)``.

    Shared by ``check_approval`` and ``resume`` so the two can never disagree
    about what "safe to send" means. Resuming used to check nothing at all,
    which was harmless only because a paused campaign could not be edited; once
    it can be, an unapproved message swapped in while paused would go straight
    out on resume.
    """
    problems: list[str] = []
    warnings: list[str] = []

    if total == 0:
        problems.append("no recipients queued - build the queue first")
    if campaign.template_id is None:
        problems.append("no template selected")
    elif session.get(Template, campaign.template_id) is None:
        problems.append("selected template no longer exists")
    if campaign.schedule is None:
        problems.append("no schedule set")
    if campaign.previewed_at is None:
        problems.append("no dry-run preview has been generated for this campaign")
    if campaign.queue_built_at is None:
        # Not "the selection changed": the stamp is cleared by a changed
        # selection, a changed template, a changed per-company cap, or simply
        # never having been built. Naming one of those as the cause was wrong
        # most of the time, and sent you looking at a selection that was fine.
        problems.append(
            "the send list is out of date - build it again on step 1"
            if campaign.selections
            else "no send list has been built - choose recipients and build it on step 1"
        )

    if not campaign.dry_run:
        problems.extend(settings.check_ready_to_send())
        problems.extend(unapproved_templates(session, campaign, settings))

    if campaign.schedule is not None:
        try:
            plan = plan_schedule(
                _request_from(campaign.schedule),
                total,
                settings.daily_cap,
                warmup_enabled=settings.warmup_enabled,
                days_already_sending=sending_days_before(session, date.today()),
                # This gate reads warnings only. Suggestions belong to the
                # schedule form, where there is a field to act on them, and
                # computing one here would plan the campaign a second time on
                # every readiness check to throw the answer away.
                _with_suggestions=False,
            )
            warnings.extend(plan.warnings)
        except ScheduleError as exc:
            problems.append(str(exc))

    other = running_campaign(session)
    if other is not None and other.id != campaign.id:
        warnings.append(
            f"campaign #{other.id} is currently running; this one will start when that finishes"
        )

    return problems, warnings


def check_approval(
    session: Session, campaign: Campaign, settings: Settings
) -> ApprovalCheck:
    """Every gate, evaluated at once so the UI can show a checklist."""
    progress = campaign_progress(session, campaign.id)
    total = progress["pending"]

    problems, warnings = _gate_problems(session, campaign, settings, total)
    if campaign.state != CampaignState.DRAFT.value:
        problems.insert(0, f"campaign is {campaign.state}, not a draft")

    requires = total >= settings.confirm_threshold
    return ApprovalCheck(
        problems=problems,
        warnings=warnings,
        total=total,
        requires_confirmation=requires,
        confirmation_token=str(total),
    )


def check_resume(
    session: Session, campaign: Campaign, settings: Settings
) -> ApprovalCheck:
    """The same gates, for a paused campaign about to start again.

    A paused campaign is editable, so between pausing and resuming its message,
    recipients and schedule may all have changed. Resume is therefore a second
    approval, and it asks exactly the questions the first one did.
    """
    progress = campaign_progress(session, campaign.id)
    total = progress["pending"]

    problems, warnings = _gate_problems(session, campaign, settings, total)
    if campaign.state != CampaignState.PAUSED.value:
        problems.insert(0, f"campaign is {campaign.state}, not paused")

    return ApprovalCheck(
        problems=problems,
        warnings=warnings,
        total=total,
        # Already confirmed once, at approval. Asking again on every resume
        # would train you to type the number without reading it.
        requires_confirmation=False,
        confirmation_token=str(total),
    )


def approve(
    session: Session,
    campaign: Campaign,
    settings: Settings,
    confirmation: str | None = None,
) -> ApprovalCheck:
    """Move a draft to ``queued``.  Raises :class:`CampaignError` if a gate fails."""
    check = check_approval(session, campaign, settings)
    if not check.ok:
        raise CampaignError("; ".join(check.problems))
    if check.requires_confirmation and (confirmation or "").strip() != check.confirmation_token:
        raise CampaignError(
            f"this campaign will mail {check.total} people. "
            f"Type {check.confirmation_token} to confirm."
        )

    mark_queued(session, campaign.id)
    campaign.state = CampaignState.QUEUED.value
    campaign.approved_at = datetime.now()
    record_event(
        session,
        "campaign.approved",
        f"Campaign #{campaign.id} '{campaign.name}' approved: {check.total} recipients",
        payload={"campaign_id": campaign.id, "total": check.total},
    )
    session.flush()
    return check


def pause(
    session: Session,
    campaign: Campaign,
    reason: str = "",
    facts: dict[str, Any] | None = None,
) -> None:
    """Hold a campaign without ending it.

    ``reason`` is the whole difference between the two kinds of pause, and the
    product reads it in three places:

    * empty means **you** paused it, from the screen or the CLI. Recorded at
      ``info``, so it is not announced - a message telling you what you just did
      is the noise that trains you to ignore the channel.
    * set means **the campaign paused itself** - a bounce spike, an SMTP auth
      failure, a template that will not render, a missing schedule. Recorded at
      ``high``, which is what ``maintenance.drain_event_alerts`` claims, so it
      reaches you within a minute.

    It is also stored on ``campaign.last_error`` and serialised, which is how the
    campaign screen can say *why* rather than only *paused*.

    ``facts`` are the numbers the decision was made on, kept in the event payload
    so the alert can show them. The alert is composed about a minute later by
    ``drain_event_alerts``, which is a different component in a different
    session, so the payload is the only way for them to travel. The alternative -
    recomputing the rate when the alert is written - would put a second source of
    truth beside the one that actually paused the campaign, and they would
    disagree the first time a bounce landed in between.
    """
    if campaign.state not in (CampaignState.RUNNING.value, CampaignState.QUEUED.value):
        raise CampaignError(f"campaign #{campaign.id} is {campaign.state} and cannot be paused")
    campaign.state = CampaignState.PAUSED.value
    campaign.last_error = reason
    record_event(
        session,
        "campaign.paused",
        f"Campaign #{campaign.id} paused" + (f": {reason}" if reason else ""),
        level="high" if reason else "info",
        # `reason` is in the payload as well as in the message and on
        # `campaign.last_error`, so a later reader can compare the pause it found
        # against the one still in force without slicing prose out of a sentence.
        payload={"campaign_id": campaign.id, "reason": reason, **(facts or {})},
    )
    session.flush()

    # Tell any console that happens to be open, so a campaign that stops itself
    # is visible within a second instead of on the next reload.  Imported here,
    # not at module scope: `app.sending`'s package __init__ pulls in the worker,
    # which imports this module - the same cycle documented in
    # `selection.resolve_selection`.
    from app.sending.broadcast import broadcaster

    broadcaster.publish_threadsafe(
        {
            "type": "campaign.paused",
            "campaign_id": campaign.id,
            "name": campaign.name,
            "reason": reason,
            "automatic": bool(reason),
        }
    )


def resume(session: Session, campaign: Campaign, settings: Settings) -> ApprovalCheck:
    """Start a paused campaign again, re-checking every gate first.

    Resume used to check nothing beyond the state, which was safe only while a
    paused campaign could not be changed. It can be now, so this is a second
    approval: the message must still be one you have read and approved, the
    preview must still describe what would go out, and the send list must still
    be current.

    ``mark_queued`` runs for the same reason it runs in ``approve`` - recipients
    added while the campaign was paused are still ``new``, and without this they
    would never be reserved against another campaign picking them up.
    """
    check = check_resume(session, campaign, settings)
    if not check.ok:
        raise CampaignError("; ".join(check.problems))

    mark_queued(session, campaign.id)
    campaign.state = CampaignState.QUEUED.value
    campaign.last_error = ""
    record_event(
        session,
        "campaign.resumed",
        f"Campaign #{campaign.id} resumed - {check.total} still to send",
        payload={"campaign_id": campaign.id, "total": check.total},
    )
    session.flush()
    return check


def stop(session: Session, campaign: Campaign) -> None:
    """End a campaign for good, releasing the addresses it had reserved.

    A stop that had already mailed people is recorded at ``high`` so the alert
    bridge announces it - stopping after 200 sends was completely silent, while
    the kill switch was loud. A stop with nothing sent stays at ``info``: there
    is no outcome to report, and a message about it would be noise.
    """
    if campaign.state in (CampaignState.DONE.value, CampaignState.STOPPED.value):
        return
    release_queued(session, campaign.id)
    campaign.state = CampaignState.STOPPED.value
    campaign.finished_at = datetime.now()
    session.flush()

    # Read after the state change, so the summary describes the campaign as it
    # now stands rather than as it was a line ago.
    outcome = campaign_outcome(session, campaign.id)
    record_event(
        session,
        "campaign.stopped",
        summary.stopped(outcome) if outcome["sent"] else f"Campaign #{campaign.id} stopped",
        level="high" if outcome["sent"] else "info",
        payload={"campaign_id": campaign.id},
    )
    session.flush()


def finish(session: Session, campaign: Campaign) -> None:
    # Release anything still flagged `queued`.  Only `stop` and `kill_all` used
    # to do this, so recipients whose entry ended skipped or failed stayed
    # `queued` for ever - and a dry run, which skips every entry, stranded its
    # whole selection permanently.
    release_queued(session, campaign.id)
    campaign.state = CampaignState.DONE.value
    campaign.finished_at = datetime.now()
    progress = campaign_progress(session, campaign.id)
    record_event(
        session,
        "campaign.finished",
        f"Campaign #{campaign.id} finished - {progress['sent']} sent, "
        f"{progress['failed']} failed, {progress['skipped']} skipped",
        payload={"campaign_id": campaign.id, **progress},
    )
    session.flush()


def kill_all(session: Session, reason: str = "manual kill switch") -> int:
    """Stop everything now.  The panic button."""
    active = list(
        session.execute(
            select(Campaign).where(
                Campaign.state.in_(
                    [
                        CampaignState.RUNNING.value,
                        CampaignState.QUEUED.value,
                        CampaignState.PAUSED.value,
                    ]
                )
            )
        ).scalars()
    )
    for campaign in active:
        release_queued(session, campaign.id)
        campaign.state = CampaignState.STOPPED.value
        campaign.finished_at = datetime.now()
        campaign.last_error = reason
    record_event(
        session,
        "kill_switch",
        f"Kill switch: stopped {len(active)} campaign(s) - {reason}",
        level="critical",
    )
    session.flush()
    return len(active)


def _request_from(schedule: CampaignSchedule) -> ScheduleRequest:
    return ScheduleRequest(
        daily_quota=schedule.daily_quota,
        window_start=schedule.window_start,
        window_end=schedule.window_end,
        weekdays=schedule.weekdays,
        delay_seconds=schedule.delay_seconds,
        jitter=schedule.jitter,
        batch_size=schedule.batch_size,
        batch_pause_minutes=schedule.batch_pause_minutes,
        per_domain_cap=schedule.per_domain_cap,
        start_date=schedule.start_date if isinstance(schedule.start_date, date) else None,
        timezone=schedule.timezone,
    )


