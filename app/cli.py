"""Command line, with the same powers as the web UI.

Every command goes through the same service functions the API uses, so a
campaign built here obeys the identical guard rails - the CLI is a second skin,
not a back door.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime
from pathlib import Path
from typing import Annotated

import typer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import blocklist
from app import logging as applog
from app.campaigns import service, triage
from app.campaigns.schedule import ScheduleError, ScheduleRequest
from app.campaigns.selection import resolve_selection
from app.db.engine import create_all, session_scope
from app.db.models import Recipient, RecipientSource, SelectionMode, Send, Source, Template
from app.db.repositories import (
    RecipientFilter,
    campaign_progress,
    list_recipients,
    record_event,
    send_stats,
    source_summary,
)
from app.extract.build import extract, format_report, write_report
from app.extract.ingest import ingest
from app.inbox import scan_bounces, scan_replies
from app.inbox.reconcile import reconcile as reconcile_sent
from app.notify import NotificationDispatcher, Severity, build_notifier
from app.sending import selftest
from app.sending.smtp_client import GmailSender
from app.sending.templates import approval_state, seed_defaults
from app.settings import get_settings

app = typer.Typer(help="Extract contact addresses and drip a job application over them.")
campaign_app = typer.Typer(help="Build, inspect and control campaigns.")
app.add_typer(campaign_app, name="campaign")

echo = typer.echo


def _bootstrap() -> None:
    settings = get_settings()
    applog.configure(settings.log_level, json_output=False)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    # Alembic owns the Postgres schema. Creating tables here as well would let a
    # failed migration hide behind a schema the CLI quietly built.
    if settings.database_url.startswith("sqlite"):
        create_all()
    with session_scope() as session:
        seed_defaults(session)
        blocklist.import_file(session, settings.suppression_file)


# --- extraction ------------------------------------------------------------


@app.command("extract")
def extract_cmd(
    input_dir: Annotated[Path | None, typer.Option("--input", help="Folder to scan")] = None,
    save_json: Annotated[bool, typer.Option(help="Also write data/emails_db.json")] = True,
) -> None:
    """Rescan the corpus and load the results into the database."""
    _bootstrap()
    settings = get_settings()
    source_dir = input_dir or settings.input_dir
    if not source_dir.exists():
        raise typer.BadParameter(f"input folder not found: {source_dir}")

    legacy = [source_dir.parent / "emails.json", source_dir.parent / "emails1.json"]
    echo(f"Scanning {source_dir} ...")
    result = extract(source_dir, legacy_files=[p for p in legacy if p.exists()])
    echo(format_report(result))

    if save_json:
        path = write_report(result, settings.report_file)
        echo(f"\nReport written to {path}")

    with session_scope() as session:
        report = ingest(session, result)
    echo(
        f"Database: {report.created} new, {report.updated} updated, "
        f"{report.protected} protected (already contacted or hand-triaged)"
    )


# --- browsing --------------------------------------------------------------


@app.command()
def sources() -> None:
    """List source files with their address counts."""
    _bootstrap()
    with session_scope() as session:
        rows = source_summary(session)
    width = max((len(r["filename"]) for r in rows), default=10)
    for row in rows:
        echo(
            f"{row['filename']:<{width}}  available {row['available']:>5}  "
            f"clean {row['clean']:>5}  repaired {row['repaired']:>4}  "
            f"suspect {row['suspect']:>5}  contacted {row['contacted']:>5}"
        )
    echo(f"\n{len(rows)} sources, {sum(r['available'] for r in rows)} addresses available")


@app.command()
def recipients(
    source: Annotated[str | None, typer.Option(help="Source filename")] = None,
    quality: Annotated[str | None, typer.Option(help="clean, repaired or suspect")] = None,
    status: Annotated[str | None, typer.Option(help="new, sent, bounced, replied, blocked")] = None,
    domain: Annotated[str | None, typer.Option(help="Substring of the domain")] = None,
    local: Annotated[str | None, typer.Option(help="Substring of the local part")] = None,
    limit: int = 50,
) -> None:
    """Search addresses using the same filters as the web UI."""
    _bootstrap()
    filters = RecipientFilter(
        source=source,
        quality=[quality] if quality else [],
        status=[status] if status else [],
        domain=domain,
        local_part=local,
    )
    with session_scope() as session:
        rows = list_recipients(session, filters, limit=limit)
        for recipient in rows:
            echo(f"{recipient.email:<45} {recipient.quality:<9} {recipient.status}")
        echo(f"\n{len(rows)} shown")


# --- campaigns -------------------------------------------------------------


@campaign_app.command("new")
def campaign_new(
    name: str,
    source: Annotated[str | None, typer.Option(help="Add a whole source file")] = None,
    quality: Annotated[str, typer.Option(help="Comma-separated qualities")] = "clean,repaired",
    local: Annotated[str | None, typer.Option(help="Local-part filter, e.g. rh")] = None,
    template: Annotated[str, typer.Option(help="Template name")] = "en_initial",
    dry_run: bool = False,
    ab_test: Annotated[bool, typer.Option(help="Rotate through both variants")] = False,
) -> None:
    """Create a draft campaign, optionally seeded with a source or a filter."""
    _bootstrap()
    with session_scope() as session:
        found = session.query(Template).filter(Template.name == template).first()
        if found is None:
            raise typer.BadParameter(f"template {template!r} not found")
        campaign = service.create_campaign(session, name, found.id)
        campaign.dry_run = dry_run
        campaign.ab_test = ab_test

        if source:
            service.add_selection(
                session, campaign, SelectionMode.INCLUDE_SOURCE, {"source": source}
            )
        if local:
            service.add_selection(
                session,
                campaign,
                SelectionMode.INCLUDE_FILTER,
                {"local_part": local, "quality": quality.split(",")},
            )
        echo(f"Created campaign #{campaign.id} '{campaign.name}' (draft)")


@campaign_app.command("pick")
def campaign_pick(
    campaign_id: int,
    email: Annotated[list[str], typer.Option("--email", help="Address to include")],
    exclude: bool = False,
) -> None:
    """Include or exclude individual addresses by hand."""
    _bootstrap()
    mode = SelectionMode.EXCLUDE_ONE if exclude else SelectionMode.INCLUDE_ONE
    with session_scope() as session:
        campaign = service.get_campaign(session, campaign_id)
        applied = 0
        for raw in email:
            address = raw.strip().lower()
            # A pick that matches nothing would otherwise vanish silently, and
            # the count alone would not show it.
            if session.query(Recipient).filter(Recipient.email == address).first() is None:
                echo(f"! {address} is not in the database - skipped")
                continue
            service.add_selection(session, campaign, mode, {"email": address})
            applied += 1
        _, summary = resolve_selection(
            session, campaign, per_domain_cap=get_settings().max_per_domain_per_campaign
        )
        echo(
            f"{'Excluded' if exclude else 'Included'} {applied} of {len(email)} address(es); "
            f"selection now {summary.selected} recipients"
        )


@campaign_app.command("schedule")
def campaign_schedule(
    campaign_id: int,
    per_day: Annotated[int, typer.Option(help="Emails per day")] = 50,
    window: Annotated[str, typer.Option(help="e.g. 09:00-17:00")] = "09:00-17:00",
    weekdays: str = "mon,tue,wed,thu,fri",
    delay: Annotated[int, typer.Option(help="Seconds between emails")] = 90,
    batch_size: int = 5,
    batch_pause: Annotated[int, typer.Option(help="Minutes between batches")] = 15,
    per_domain: Annotated[int, typer.Option(help="Max addresses per company")] = 2,
    start: Annotated[str | None, typer.Option(help="YYYY-MM-DD")] = None,
) -> None:
    """Set the pace, and print the resulting plan."""
    _bootstrap()
    settings = get_settings()
    start_at, end_at = window.split("-")
    request = ScheduleRequest(
        daily_quota=per_day,
        window_start=start_at.strip(),
        window_end=end_at.strip(),
        weekdays=weekdays,
        delay_seconds=delay,
        batch_size=batch_size,
        batch_pause_minutes=batch_pause,
        per_domain_cap=per_domain,
        start_date=date.fromisoformat(start) if start else None,
        timezone=settings.tz,
    )
    with session_scope() as session:
        campaign = service.get_campaign(session, campaign_id)
        chosen, _ = resolve_selection(session, campaign, per_domain_cap=per_domain)
        try:
            plan = service.set_schedule(session, campaign, request, settings, len(chosen))
        except ScheduleError as exc:
            echo(f"Refused: {exc}")
            raise typer.Exit(code=1) from exc
        echo(plan.summary)
        for warning in plan.warnings:
            echo(f"  ! {warning}")


@campaign_app.command("queue")
def campaign_queue(campaign_id: int) -> None:
    """Materialise the send list so it can be reviewed."""
    _bootstrap()
    settings = get_settings()
    with session_scope() as session:
        campaign = service.get_campaign(session, campaign_id)
        result = service.build_queue(session, campaign, settings)
    echo(json.dumps(result, indent=2))


@campaign_app.command("preview")
def campaign_preview(campaign_id: int, samples: int = 3) -> None:
    """Render sample messages to disk.  Required before approval."""
    _bootstrap()
    settings = get_settings()
    from app.sending.smtp_client import build_message, write_preview
    from app.sending.templates import render

    with session_scope() as session:
        campaign = service.get_campaign(session, campaign_id)
        template = session.get(Template, campaign.template_id) if campaign.template_id else None
        if template is None:
            raise typer.BadParameter("campaign has no template")
        cap = campaign.schedule.per_domain_cap if campaign.schedule else (
            settings.max_per_domain_per_campaign
        )
        chosen, _ = resolve_selection(session, campaign, per_domain_cap=cap)
        if not chosen:
            raise typer.BadParameter("selection is empty")
        resume = settings.resume_for(template.name)
        attachment = resume if resume.is_file() else None
        if attachment is None:
            echo(f"! No CV at {resume} - previews will have no attachment")
        for index, recipient in enumerate(chosen[:samples], start=1):
            rendered = render(template, recipient.email, settings)
            message = build_message(
                to=recipient.email,
                subject=rendered.subject,
                body=rendered.body,
                settings=settings,
                attachment=attachment,
            )
            path = write_preview(
                message, settings.preview_dir / f"campaign-{campaign.id}", index
            )
            echo(f"{recipient.email} -> {path}")
        campaign.previewed_at = datetime.now()


@campaign_app.command("approve")
def campaign_approve(
    campaign_id: int,
    confirm: Annotated[str, typer.Option(help="Recipient count, for large campaigns")] = "",
) -> None:
    """Move a draft to queued so the worker picks it up."""
    _bootstrap()
    settings = get_settings()
    with session_scope() as session:
        campaign = service.get_campaign(session, campaign_id)
        check = service.check_approval(session, campaign, settings)
        for warning in check.warnings:
            echo(f"! {warning}")
        if not check.ok:
            for problem in check.problems:
                echo(f"x {problem}")
            raise typer.Exit(code=1)
        try:
            service.approve(session, campaign, settings, confirm)
        except service.CampaignError as exc:
            echo(f"Refused: {exc}")
            raise typer.Exit(code=1) from exc
        echo(f"Campaign #{campaign.id} approved: {check.total} recipients queued")


@campaign_app.command("clone")
def campaign_clone(campaign_id: int, name: str = "") -> None:
    """Copy a campaign into a new draft, so a stopped one can be reused."""
    _bootstrap()
    with session_scope() as session:
        original = service.get_campaign(session, campaign_id)
        clone = service.clone_campaign(session, original, name)
        echo(f"Created campaign #{clone.id} '{clone.name}' from #{campaign_id}")


@campaign_app.command("pause")
def campaign_pause(campaign_id: int, reason: str = "") -> None:
    """Pause a campaign.  Unlike stop, this is reversible."""
    _bootstrap()
    with session_scope() as session:
        service.pause(session, service.get_campaign(session, campaign_id), reason)
    echo(f"Campaign #{campaign_id} paused")


@campaign_app.command("resume")
def campaign_resume(campaign_id: int) -> None:
    """Resume a paused campaign, re-checking every gate first."""
    _bootstrap()
    settings = get_settings()
    with session_scope() as session:
        try:
            check = service.resume(
                session, service.get_campaign(session, campaign_id), settings
            )
        except service.CampaignError as exc:
            echo(f"Cannot resume campaign #{campaign_id}:")
            for problem in str(exc).split("; "):
                echo(f"  x {problem}")
            raise typer.Exit(code=1) from exc
    echo(f"Campaign #{campaign_id} resumed - {check.total} still to send")


@campaign_app.command("stop")
def campaign_stop(campaign_id: int) -> None:
    """Stop a campaign for good.  Use pause if you might resume it."""
    _bootstrap()
    with session_scope() as session:
        service.stop(session, service.get_campaign(session, campaign_id))
    echo(f"Campaign #{campaign_id} stopped")


# --- blacklist -------------------------------------------------------------


block_app = typer.Typer(help="Addresses and domains that must never be contacted.")
app.add_typer(block_app, name="block")


@block_app.command("add")
def block_add(
    pattern: Annotated[list[str], typer.Argument(help="Address, or bare domain")],
    reason: str = "",
) -> None:
    """Blacklist addresses or whole domains."""
    _bootstrap()
    settings = get_settings()
    with session_scope() as session:
        for entry in pattern:
            _, blocked = blocklist.add(session, entry, reason=reason)
            echo(f"{entry}: blocked {blocked} recipient(s)")
        blocklist.export_file(session, settings.suppression_file)


@block_app.command("remove")
def block_remove(pattern: Annotated[list[str], typer.Argument(help="Pattern to lift")]) -> None:
    """Remove entries from the blacklist."""
    _bootstrap()
    settings = get_settings()
    with session_scope() as session:
        for entry in pattern:
            released = blocklist.remove(session, entry)
            echo(f"{entry}: released {released} recipient(s)")
        blocklist.export_file(session, settings.suppression_file)


@block_app.command("list")
def block_list() -> None:
    """Show the blacklist."""
    _bootstrap()
    with session_scope() as session:
        rows = blocklist.entries(session)
        for entry in rows:
            note = f"  ({entry.reason})" if entry.reason else ""
            echo(f"{entry.pattern:<45} {entry.kind:<7} {entry.source}{note}")
        echo(f"\n{len(rows)} entries, {blocklist.blocked_count(session)} recipients blocked")


# --- triage ----------------------------------------------------------------


triage_app = typer.Typer(help="Decide about addresses the extractor was unsure of.")
app.add_typer(triage_app, name="triage")


def _recipient_by_email(session: Session, email: str) -> Recipient:
    row = (
        session.execute(select(Recipient).where(Recipient.email == email.strip().lower()))
        .scalars()
        .first()
    )
    if row is None:
        raise typer.BadParameter(f"no recipient with the address {email!r}")
    return row


@triage_app.command("list")
def triage_list(
    decided: Annotated[str, typer.Option(help="dropped | kept | fixed | any")] = "",
    limit: int = 20,
) -> None:
    """Show what is waiting, or what has already been decided."""
    _bootstrap()
    with session_scope() as session:
        query = select(Recipient)
        if decided:
            query = query.where(Recipient.triage_decision != "") if decided == "any" else (
                query.where(Recipient.triage_decision == decided)
            )
        else:
            query = query.where(
                Recipient.quality.in_(("suspect", "repaired")),
                Recipient.triage_note == "",
            )
        for row in session.execute(query.order_by(Recipient.email).limit(limit)).scalars():
            state = row.triage_decision or row.suspect_reason or "-"
            echo(f"{row.email:<44} {state:<12} raw={row.raw or '-'}")


@triage_app.command("decide")
def triage_decide(
    email: Annotated[str, typer.Argument(help="The address as it stands now")],
    decision: Annotated[str, typer.Argument(help="approve | reject | fix | restore")],
    corrected: Annotated[str, typer.Option(help="The right address, for `fix`")] = "",
    note: str = "",
) -> None:
    """Apply one decision.

    The same code the API calls, so the guards are identical: a restore or a
    correction cannot lift a block that came from the blacklist or from someone
    asking not to be contacted.
    """
    _bootstrap()
    if decision not in ("approve", "reject", "fix", "restore"):
        raise typer.BadParameter("decision must be approve, reject, fix or restore")
    with session_scope() as session:
        recipient = _recipient_by_email(session, email)
        try:
            result = triage.decide(
                session, recipient, decision,  # type: ignore[arg-type]
                corrected_email=corrected, note=note,
            )
        except triage.TriageError as exc:
            echo(f"! {exc}")
            raise typer.Exit(1) from exc
        echo(f"{result.email}: {result.triage_decision or 'undecided'} ({result.status})")
        if result.warning:
            echo(f"! {result.warning}")


# --- templates -------------------------------------------------------------


template_app = typer.Typer(help="Review the messages before they go to strangers.")
app.add_typer(template_app, name="template")


def _template_by_name(session: Session, name: str) -> Template:
    template = (
        session.execute(select(Template).where(Template.name == name)).scalars().first()
    )
    if template is None:
        raise typer.BadParameter(f"no template called {name!r}")
    return template


@template_app.command("list")
def template_list() -> None:
    """Show every template and whether it may be used by a live campaign."""
    _bootstrap()
    with session_scope() as session:
        rows = list(
            session.execute(select(Template).order_by(Template.step, Template.variant)).scalars()
        )
        for template in rows:
            kind = "initial" if template.step == 0 else f"follow-up {template.step}"
            echo(f"{template.name:<20} {kind:<14} {approval_state(template)}")


@template_app.command("test")
def template_test(name: Annotated[str, typer.Argument(help="Template name")]) -> None:
    """Send a template to yourself, rendered against mock data."""
    _bootstrap()
    settings = get_settings()
    with session_scope() as session:
        template = _template_by_name(session, name)
        try:
            result = selftest.send_test(session, template, settings)
        except selftest.SelfTestError as exc:
            raise typer.Exit(1) from exc
        echo(f"Sent to {result.to}" + ("" if result.attached else "  ! no CV attached"))
        echo("Read it, then: mailer template approve " + name)


@template_app.command("approve")
def template_approve(name: Annotated[str, typer.Argument(help="Template name")]) -> None:
    """Record that you read the test and the wording is good to send."""
    _bootstrap()
    with session_scope() as session:
        template = _template_by_name(session, name)
        try:
            selftest.approve(session, template)
        except selftest.SelfTestError as exc:
            echo(f"! {exc}")
            raise typer.Exit(1) from exc
        echo(f"{name} approved")


@app.command()
def purge(
    never_contacted: Annotated[
        bool, typer.Option(help="Delete addresses that were never written to")
    ] = False,
    source: Annotated[str | None, typer.Option(help="Limit to one source file")] = None,
    confirm: Annotated[str, typer.Option(help="Type DELETE to proceed")] = "",
) -> None:
    """Permanently delete recipient rows.

    This database holds around nine thousand contact addresses scraped from
    company directories, many of them named individuals. "Delete my data" was
    previously not executable: blacklisting an address deliberately *keeps* the
    row, because forgetting someone is how you mail them again by accident.

    Deletes only addresses with no send history, so the record of who was
    contacted - the one thing here that cannot be reconstructed - is never the
    thing that goes. Blacklist entries are untouched and keep working, since
    they match on the address rather than on a row.
    """
    _bootstrap()
    if not never_contacted:
        raise typer.BadParameter(
            "pass --never-contacted; there is deliberately no option to delete "
            "addresses that were written to, because the send log is what stops "
            "them being contacted again"
        )

    with session_scope() as session:
        query = select(Recipient).where(
            ~select(Send.id).where(Send.recipient_id == Recipient.id).exists()
        )
        if source:
            query = query.join(
                RecipientSource, RecipientSource.recipient_id == Recipient.id
            ).join(Source, RecipientSource.source_id == Source.id).where(
                Source.filename == source
            )
        rows = list(session.execute(query).scalars())

        if not rows:
            echo("Nothing to delete.")
            return
        if confirm.strip() != "DELETE":
            echo(f"{len(rows)} address(es) would be deleted permanently.")
            for row in rows[:5]:
                echo(f"  {row.email}")
            if len(rows) > 5:
                echo(f"  ... and {len(rows) - 5} more")
            echo("\nRe-run with --confirm DELETE to proceed.")
            raise typer.Exit(1)

        for row in rows:
            session.delete(row)
        record_event(
            session,
            "recipients.purged",
            f"{len(rows)} never-contacted address(es) deleted"
            + (f" from {source}" if source else ""),
            level="high",
        )
        echo(f"Deleted {len(rows)} address(es).")


@app.command("backfill-bounce-reasons")
def backfill_bounce_reasons() -> None:
    """Fill in why the already-recorded bounces failed, from the DSNs still in the inbox.

    A one-off. The bounce rate has been measured since the guard was written and
    the *reason* was never stored, so every bounced row carries the same
    placeholder - which makes a rate built from guessed addresses and a rate
    built from a blocked sender look identical.

    Deliberately a command rather than a change to the hourly scan: that scan
    skips addresses already marked bounced on purpose, and making it re-examine
    settled rows would reopen them on every future run to fix something that
    needs fixing once. This writes one column and nothing else.
    """
    _bootstrap()
    from app.inbox.bounces import backfill_reasons

    with session_scope() as session:
        filled = backfill_reasons(session, get_settings())

    if not filled:
        echo("Nothing to fill in - every bounce already has a reason.")
        return
    for reason, count in sorted(filled.items(), key=lambda kv: -kv[1]):
        echo(f"{count:>4}  {reason}")
    echo(f"{sum(filled.values()):>4}  total")


@app.command()
def kill(reason: str = "cli kill switch") -> None:
    """Stop every campaign immediately."""
    _bootstrap()
    with session_scope() as session:
        stopped = service.kill_all(session, reason)
    echo(f"Stopped {stopped} campaign(s)")


# --- operations ------------------------------------------------------------


@app.command()
def status() -> None:
    """Show what is running and how the numbers look."""
    _bootstrap()
    settings = get_settings()
    problems = settings.check_ready_to_send()
    with session_scope() as session:
        from app.db.repositories import running_campaign

        campaign = running_campaign(session)
        # All time: this line is labelled "Totals", and the default window
        # would quietly make it the last 30 days now that it applies.
        stats = send_stats(session, days=None)
        if campaign is not None:
            echo(
                f"Running: #{campaign.id} '{campaign.name}' "
                f"{campaign_progress(session, campaign.id)}"
            )
        else:
            echo("No campaign running")
        echo(
            f"Totals: {stats['sent_total']} sent, {stats['bounced']} bounced, "
            f"{stats['replied']} replies ({stats['reply_rate']:.1%})"
        )
    if problems:
        echo("\nNot ready to send:")
        for problem in problems:
            echo(f"  x {problem}")


@app.command("scan-inbox")
def scan_inbox() -> None:
    """Scan for bounces and replies now."""
    _bootstrap()
    settings = get_settings()
    with session_scope() as session:
        bounces = scan_bounces(session, settings)
        replies = scan_replies(session, settings)
    echo(f"Bounces: {json.dumps(bounces.as_dict())}")
    echo(f"Replies: {json.dumps(replies.as_dict())}")


@app.command()
def reconcile(
    apply: Annotated[bool, typer.Option("--apply", help="Write the missing rows")] = False,
) -> None:
    """Find messages that were delivered but never written to the send log.

    Reports by default. Nothing inside the database can find these - a crash
    between delivery and bookkeeping rolled the transaction back atomically, so
    the database is self-consistent and simply missing a message. The mailbox's
    Sent folder is the only record that it existed.
    """
    _bootstrap()
    settings = get_settings()
    with session_scope() as session:
        report = reconcile_sent(session, settings, apply=apply)

    echo(report.summary())
    for found in report.unrecorded:
        echo(f"  {found.sent_at:%Y-%m-%d %H:%M}  {found.email}  {found.subject}")
    if report.unrecorded and not apply:
        echo(
            f"{chr(10)}Nothing was changed. Re-run with --apply to record these "
            f"{len(report.unrecorded)} message(s), so nobody is contacted twice."
        )
    if report.error:
        raise typer.Exit(code=1)


@app.command("notify-test")
def notify_test() -> None:
    """Send a test WhatsApp message."""
    _bootstrap()
    settings = get_settings()
    dispatcher = NotificationDispatcher(build_notifier(settings))
    delivered = asyncio.run(
        dispatcher.send_now(
            "test", "Test message from the mailer CLI.", Severity.HIGH
        )
    )
    echo("Delivered" if delivered else "Not delivered - check the notify settings in .env")


@app.command("smtp-check")
def smtp_check() -> None:
    """Log in to Gmail to verify the App Password."""
    _bootstrap()
    ok, detail = GmailSender(get_settings()).verify_credentials()
    echo(detail if ok else f"Failed: {detail}")
    raise typer.Exit(code=0 if ok else 1)


@app.command()
def export(out: Annotated[Path, typer.Option(help="CSV path")] = Path("data/export.csv")) -> None:
    """Export contacted addresses and their outcomes as CSV."""
    _bootstrap()
    import csv

    from sqlalchemy import select

    from app.db.models import Campaign, Recipient, Send, Template

    with session_scope() as session:
        rows = session.execute(
            select(
                Recipient.email,
                Recipient.domain,
                Recipient.status,
                Send.step,
                Send.status,
                Send.sent_at,
                Template.name,
                Template.variant,
                Campaign.name,
            )
            .join(Send, Send.recipient_id == Recipient.id)
            .join(Template, Send.template_id == Template.id, isouter=True)
            .join(Campaign, Send.campaign_id == Campaign.id, isouter=True)
            .order_by(Send.sent_at)
        ).all()
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        # Step, template and variant included so the file can answer "which pitch
        # did this company get, and did they reply?"
        writer.writerow(
            ["email", "domain", "outcome", "step", "send_status", "sent_at",
             "template", "variant", "campaign"]
        )
        writer.writerows(["" if v is None else v for v in row] for row in rows)
    echo(f"{len(rows)} rows written to {out}")


@app.command()
def backup() -> None:
    """Write a database backup now."""
    _bootstrap()
    settings = get_settings()
    dispatcher = NotificationDispatcher(build_notifier(settings))
    from app.maintenance import Maintenance

    before = path.stat().st_mtime if (
        path := settings.backup_dir / f"sender-{date.today().isoformat()}.sql.gz"
    ).exists() else None
    written = Maintenance(settings, dispatcher).write_backup()
    if written is None:
        echo("Backup skipped (see logs)")
        return
    # "Backup written" for a file it left alone is the kind of reassurance that
    # gets acted on: one dump a day is the policy, and the message has to say
    # which of the two happened.
    fresh = before is None or written.stat().st_mtime > before
    echo(
        f"Backup written to {written}"
        if fresh
        else f"Today's backup already exists at {written} - not rewritten"
    )


if __name__ == "__main__":  # pragma: no cover
    app()
