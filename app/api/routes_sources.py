"""Source files: what was extracted from each, and re-running extraction."""

from __future__ import annotations

import threading
from datetime import datetime
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException

from app.api.deps import SessionDep, SettingsDep
from app.db.engine import session_scope
from app.db.repositories import source_summary
from app.extract.build import extract, format_report, write_report
from app.extract.ingest import ingest
from app.logging import get_logger

router = APIRouter(prefix="/sources", tags=["sources"])
log = get_logger(__name__)


#: Progress of the most recent extraction, for the UI to poll.
#:
#: Extraction is a background task that takes about a minute, and until now the
#: only feedback was a toast guessing at the duration: no way to tell running
#: from finished from crashed, and a file that failed to parse never appeared
#: anywhere at all - ``ExtractionResult.errors`` was written to the JSON report
#: and dropped on the floor by the API.
#:
#: Guarded by ``_extraction_lock`` for writes; reads are of whole values only,
#: so a torn read is not possible.
_extraction: dict[str, Any] = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "stats": {},
    "errors": {},
    "error": "",
}


def _extraction_status() -> dict[str, Any]:
    return {**_extraction, "running": _extraction_lock.locked()}


@router.get("")
def list_sources(session: SessionDep) -> dict[str, Any]:
    sources = source_summary(session)
    errors = _extraction.get("errors") or {}
    return {
        # ``errors`` is merged onto each row rather than replacing anything, so
        # existing consumers of this payload are unaffected.
        "sources": [{**s, "error": errors.get(s["filename"], "")} for s in sources],
        "totals": {
            "files": len(sources),
            "clean": sum(s["clean"] for s in sources),
            "repaired": sum(s["repaired"] for s in sources),
            "suspect": sum(s["suspect"] for s in sources),
            "available": sum(s["available"] for s in sources),
            "contacted": sum(s["contacted"] for s in sources),
            "blocked": sum(s["blocked"] for s in sources),
        },
        # Files that could not be read at all have no row in `sources`, because
        # nothing was ingested from them. Reported separately so they are not
        # silently absent.
        "unreadable": [
            {"filename": name, "error": message}
            for name, message in sorted(errors.items())
            if not any(s["filename"] == name for s in sources)
        ],
        "extraction": _extraction_status(),
    }


@router.get("/status")
def extraction_status() -> dict[str, Any]:
    """Whether extraction is running, and how the last run went.

    Polled by the UI after starting a re-scan; without it the button was a
    fire-and-forget with a guessed duration in a toast.
    """
    return _extraction_status()


#: One extraction at a time.  Two concurrent runs write the same rows and race
#: on the unique index over ``recipients.email``.
_extraction_lock = threading.Lock()


@router.post("/extract")
def run_extraction(settings: SettingsDep, background: BackgroundTasks) -> dict[str, str]:
    """Re-scan the input folder.

    Runs in the background: the a large folder of PDFs takes around 40 seconds to
    parse, far too long to hold an HTTP request open.
    """
    if _extraction_lock.locked():
        raise HTTPException(status_code=409, detail="an extraction is already running")
    background.add_task(_extract_and_ingest, settings)
    return {"status": "started", "detail": "extraction running in the background"}


def _extract_and_ingest(settings: Any) -> None:
    if not _extraction_lock.acquire(blocking=False):
        log.warning("extract.skipped", reason="another extraction is already running")
        return
    _extraction.update(
        running=True, started_at=datetime.now().isoformat(timespec="seconds"),
        finished_at=None, error="",
    )
    try:
        legacy = [
            settings.input_dir.parent / "emails.json",
            settings.input_dir.parent / "emails1.json",
        ]
        result = extract(settings.input_dir, legacy_files=[p for p in legacy if p.is_file()])
        write_report(result, settings.report_file)
        with session_scope() as session:
            report = ingest(session, result)
        # One merged mapping: both sides count "sources", and passing them as two
        # ``**`` arguments raised after the addresses had already been saved.
        stats = {**result.stats, **report.as_dict()}
        _extraction.update(stats=stats, errors=dict(result.errors))
        log.info("extract.done", **stats)
        log.info("extract.report", report="\n" + format_report(result))
    except Exception as exc:
        # Recorded rather than only logged: a background task that dies leaves
        # the UI waiting for a completion that never comes.
        _extraction.update(error=f"{type(exc).__name__}: {exc}")
        log.exception("extract.failed")
    finally:
        _extraction.update(
            running=False, finished_at=datetime.now().isoformat(timespec="seconds")
        )
        _extraction_lock.release()
