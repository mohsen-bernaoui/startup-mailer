"""Application entrypoint and lifespan.

Startup order matters: configuration is validated, the schema is ensured, the
default templates are seeded, then the notification dispatcher, the send worker
and the maintenance loop start - in that order, so the first thing the worker can
do is report a problem through a dispatcher that is already listening.

Shutdown is the reverse, and gives the worker time to finish the message in
flight rather than abandoning it half-sent.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from email.utils import make_msgid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, TemplateNotFound
from sqlalchemy.engine import make_url

from app import __version__, blocklist
from app import logging as applog
from app.api import api_router, versioned_router
from app.api.deps import runtime
from app.campaigns.materialize import settle_stale_claims
from app.campaigns.schedule import warmup_quota
from app.db.engine import create_all, session_scope
from app.db.repositories import (
    campaigns_overview,
    last_event,
    record_event,
    running_campaign,
    sending_days_before,
    sends_today,
)
from app.maintenance import Maintenance
from app.notify import NotificationDispatcher, Severity, build_notifier, compose
from app.sending import policy
from app.sending.scheduler import Worker
from app.sending.templates import seed_defaults
from app.settings import get_settings

STATIC_DIR = Path(__file__).resolve().parent / "web" / "static"
#: Outside the ``/static`` mount, so a partial is never served on its own.
TEMPLATE_DIR = Path(__file__).resolve().parent / "web" / "templates"

#: The console's markup, composed from partials at request time.
#:
#: The delimiters are deliberately **not** Jinja's defaults. The Message screen
#: documents the email templates' own syntax - it prints ``{{ sender_name }}``
#: and ``{% if company %}`` as the variables you may use - and with the default
#: delimiters Jinja evaluated that documentation and rendered it as nothing.
#: Composing with ``<% %>`` leaves every brace in the markup untouched.
_pages = Environment(
    loader=FileSystemLoader(TEMPLATE_DIR),
    autoescape=True,
    keep_trailing_newline=True,
    block_start_string="<%",
    block_end_string="%>",
    variable_start_string="<<",
    variable_end_string=">>",
    comment_start_string="<#",
    comment_end_string="#>",
)


def _refuse_multiple_workers() -> None:
    """This process owns the sender, and there can only be one of it.

    Every worker process would start its own :class:`Worker` and its own
    maintenance loop, and both would send mail. The partial unique index
    ``one_running_campaign`` limits the damage to duplicate *sends* rather than
    duplicate campaigns, but it is a backstop, not a design.

    The assumption was previously undocumented and unenforced, so a well-meant
    ``--workers 4`` would have doubled or quadrupled the send rate against a
    Gmail account whose whole protection is a careful pace.
    """
    workers = os.getenv("WEB_CONCURRENCY") or os.getenv("UVICORN_WORKERS")
    if workers and workers.strip().isdigit() and int(workers) > 1:
        raise RuntimeError(
            f"This application must run as a single process (found {workers} workers). "
            "Each worker starts its own send loop, so several would mail the same "
            "list in parallel and blow through the daily pacing. Remove "
            "WEB_CONCURRENCY, or scale by raising the campaign's daily quota."
        )


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    applog.configure(settings.log_level, settings.log_json)
    log = applog.get_logger("app.main")
    _refuse_multiple_workers()

    for directory in (settings.data_dir, settings.preview_dir, settings.backup_dir):
        directory.mkdir(parents=True, exist_ok=True)
    _seed_suppression_file(settings.suppression_file)

    # Alembic owns the Postgres schema; the entrypoint runs it before we start.
    # Creating tables here as well would let a failed migration hide behind an
    # unversioned schema built by the app. SQLite has no migration step, so it
    # still needs this.
    if settings.database_url.startswith("sqlite"):
        create_all()

    with session_scope() as session:
        # Before the worker starts, so its first tick sees a consistent queue.
        # An entry left `sending` by a killed process is not pending, so a
        # campaign whose only remaining work is that entry would otherwise be
        # declared finished with a delivery unresolved.
        stranded = settle_stale_claims(session)
        seeded = seed_defaults(session)
        # Anything hand-written into suppression.txt becomes a real blacklist
        # entry, so file editing keeps working and the table stays the single
        # place the UI and the worker both look.
        imported = blocklist.import_file(session, settings.suppression_file)
        blocklist.apply_all(session)
    if stranded:
        log.warning("queue.claims_settled", count=len(stranded), emails=stranded[:10])
    if seeded:
        log.info("templates.seeded", count=seeded)
    if imported:
        log.info("blocklist.imported", count=imported)

    problems = settings.check_ready_to_send()
    warnings = settings.check_warnings()
    _log_startup_checklist(log, settings, problems, warnings)

    dispatcher = NotificationDispatcher(
        build_notifier(settings),
        min_interval_seconds=settings.notify_min_interval_seconds,
        quiet_hours=settings.quiet_hours,
    )
    await dispatcher.start()

    worker = Worker(settings, dispatcher)
    maintenance = Maintenance(settings, dispatcher)

    runtime.dispatcher = dispatcher
    runtime.worker = worker
    runtime.maintenance = maintenance

    await worker.start()
    await maintenance.start()

    await _open_control_thread(settings, dispatcher, problems)
    log.info("app.started", version=__version__, notify_backend=dispatcher.backend_name)

    try:
        yield
    finally:
        log.info("app.stopping")
        await maintenance.stop()
        await worker.stop()
        await dispatcher.stop()
        runtime.worker = None
        runtime.maintenance = None
        runtime.dispatcher = None
        log.info("app.stopped")


def _log_startup_checklist(
    log: Any, settings: Any, problems: list[str], warnings: list[str]
) -> None:
    """Say what is and is not working, at the top of the log.

    ``docker compose logs app`` is where you go when nothing happens, and until
    now the answer was spread across a warning listing every problem at once and
    a stack trace for the ones that were fatal.  One ordered checklist, blockers
    and warnings kept apart, means the first screen answers the question.
    """
    log.info(
        "startup.checklist",
        database=make_url(settings.database_url).render_as_string(hide_password=True),
        gmail_user=settings.gmail_user or "(unset)",
        resume=str(settings.resume_path),
        resume_ok=settings.resume_path.is_file(),
        notify_backends=list(settings.notify_backends) or ["none"],
        imap=settings.imap_enabled,
        timezone=settings.tz,
    )
    for problem in problems:
        log.error("startup.blocker", detail=problem)
    for warning in warnings:
        log.warning("startup.warning", detail=warning)
    if problems:
        log.warning(
            "settings.not_ready_to_send",
            problems=problems,
            note="dry runs still work; live campaigns cannot be approved until these are fixed",
        )


#: A restart inside this window reuses the thread already open.  Without it a
#: crash loop mails you every few seconds, and the channel you would use to find
#: out why becomes the thing burying the answer.
CONTROL_THREAD_EVERY = timedelta(hours=1)

#: Module-level, because this runs outside the lifespan's local logger.
_log = applog.get_logger("app.main")


async def _open_control_thread(
    settings: Any, dispatcher: NotificationDispatcher, problems: list[str]
) -> None:
    """The thread every mail command is answered from.

    Sent with a ``Message-ID`` we choose and record, so a reply to it can be
    recognised - the same device the campaign start notice has always used,
    except that this token names **no campaign**. That is what makes it possible
    to ask a question that is not about one, which is why `stats` had nowhere to
    be asked from before.

    Sent directly rather than queued: the queue coalesces, and a digest carries
    one Message-ID for several messages, so a reply to it could not say which one
    it meant.
    """
    token = make_msgid(domain=settings.gmail_user.split("@")[-1] or "localhost")
    try:
        with session_scope() as session:
            recent = last_event(session, "notify.command_token")
            if recent is not None and datetime.now() - recent < CONTROL_THREAD_EVERY:
                _log.info("control_thread.skipped", reason="one was opened within the hour")
                return

            now = datetime.now(settings.timezone)
            campaign = running_campaign(session)
            schedule = campaign.schedule if campaign else None
            quota = schedule.daily_quota if schedule else settings.default_daily_quota
            ceiling = min(quota, settings.daily_cap)
            if settings.warmup_enabled:
                ceiling = warmup_quota(
                    policy.sending_day_index(sending_days_before(session, now.date())),
                    ceiling,
                )
            start, end = (
                (schedule.window_start, schedule.window_end)
                if schedule
                else tuple(settings.default_send_window.split("-"))
            )
            answer = compose.control_thread(
                state={
                    "ready": not problems,
                    "problems": problems,
                    "sent_today": sends_today(session, now.date()),
                    "ceiling": ceiling,
                    "window": f"{start}-{end}",
                },
                campaigns=campaigns_overview(session),
            )
            record_event(
                session,
                "notify.command_token",
                "Control thread opened - replies to it are obeyed",
                payload={"campaign_id": None, "message_id": token},
            )
    # Broad on purpose: failing to compose the welcome must not stop the app
    # from starting, and the plain fallback still says what happened.
    except Exception as exc:
        _log.warning("control_thread.compose_failed", error=str(exc))
        await dispatcher.notify(
            "app.started",
            "Mailer started but cannot send yet: " + "; ".join(problems)
            if problems
            else f"Mailer started - ready to send as {settings.gmail_user}",
            Severity.HIGH if problems else Severity.INFO,
        )
        return

    # Not CRITICAL: missing credentials are a normal state for a dry-run-only
    # setup, and CRITICAL bypasses quiet hours - so every restart woke you.
    await dispatcher.send_now(
        "app.started",
        answer.text,
        Severity.HIGH if problems else Severity.INFO,
        token,
        subject=answer.subject,
        html=answer.html,
    )


def _seed_suppression_file(path: Path) -> None:
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# Addresses and domains that must never be contacted.\n"
        "# One per line. A line starting with @ blocks the whole domain.\n"
        "# Edited here or in the UI; picked up without a restart.\n"
        "#\n"
        "# example@company.tn\n"
        "# @competitor.com\n",
        encoding="utf-8",
    )


#: Hosts a request may legitimately come from. Any port, because the published
#: port is configurable, but loopback only.
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _is_loopback(url: str) -> bool:
    """True when a browser-supplied Origin/Referer points at this machine."""
    try:
        host = urlparse(url).hostname
    except ValueError:
        return False
    return host in LOOPBACK


def create_app() -> FastAPI:
    app = FastAPI(
        title="Startup Mailer",
        version=__version__,
        description=(
            "Extracts contact addresses from scraped company directories and "
            "drips a job application over them under strict pacing."
        ),
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def same_origin_only(request: Any, call_next: Any) -> Any:
        """Refuse state-changing requests that came from another site.

        There is no authentication here on purpose, and binding to 127.0.0.1
        keeps other machines out - but a *browser* reaches loopback by design,
        so a page the operator merely visits could post to this API. Fifteen
        endpoints take no request body, so `Content-Type` never comes into it
        and an ordinary cross-origin ``<form>`` reached them with no preflight.

        That was not theoretical. A forged form post to
        ``/api/templates/{id}/approve`` returned 200 and marked an unread
        template usable, defeating the one gate that stops a message going to a
        stranger unread; another opened a real SMTP connection to Gmail.

        Checking the origin - not the identity - is the fix, and it works fine
        on an anonymous API. A browser always sends ``Origin`` on a cross-site
        form post; a request with no ``Origin`` and no ``Referer`` is not a
        browser (curl, the CLI, the Docker healthcheck) and is left alone,
        because those were never the attacker this defends against.
        """
        if request.method not in SAFE_METHODS:
            origin = request.headers.get("origin")
            referer = request.headers.get("referer")
            source = origin or referer
            if source is not None and not _is_loopback(source):
                return JSONResponse(
                    {"detail": "cross-origin request refused"}, status_code=403
                )

        response = await call_next(request)
        # Cheap, static, and they cost nothing to keep correct.
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        # `no-cache` means "revalidate before use", not "do not store". Without
        # it a browser applies heuristic freshness and may serve a stored copy
        # without asking - which is how a deploy left one running the previous
        # version of the console against the current API, calling for a payload
        # key that had been removed and an element that no longer existed.
        #
        # The console is twenty-six ES modules, each cached on its own, so the
        # failure is worse than a stale bundle: a browser can end up running some
        # new modules and some old ones, a state that matches no commit and
        # reproduces nowhere.
        #
        # Nothing served here benefits from being used unchecked - the API is
        # live data, the page is composed per request, and the modules change
        # whenever the product does. StaticFiles already sends an ETag, so
        # revalidation is a 304 with no body.
        response.headers["Cache-Control"] = "no-cache"
        return response

    app.include_router(api_router)
    app.include_router(versioned_router)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> Any:
        try:
            markup = _pages.get_template("index.html").render()
        except TemplateNotFound:  # pragma: no cover - packaging guard
            return JSONResponse({"detail": "UI not built"}, status_code=500)
        return HTMLResponse(markup)

    return app


app = create_app()
