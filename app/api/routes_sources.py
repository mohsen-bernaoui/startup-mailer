"""Source files: what was extracted from each, and re-running extraction."""

from __future__ import annotations

import threading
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


@router.get("")
def list_sources(session: SessionDep) -> dict[str, Any]:
    sources = source_summary(session)
    return {
        "sources": sources,
        "totals": {
            "files": len(sources),
            "clean": sum(s["clean"] for s in sources),
            "repaired": sum(s["repaired"] for s in sources),
            "suspect": sum(s["suspect"] for s in sources),
            "available": sum(s["available"] for s in sources),
            "contacted": sum(s["contacted"] for s in sources),
        },
    }


#: One extraction at a time.  Two concurrent runs write the same rows and race
#: on the unique index over ``recipients.email``.
_extraction_lock = threading.Lock()


@router.post("/extract")
def run_extraction(settings: SettingsDep, background: BackgroundTasks) -> dict[str, str]:
    """Re-scan the input folder.

    Runs in the background: the full corpus is 34 files and around 40 seconds of
    PDF parsing, far too long to hold an HTTP request open.
    """
    if _extraction_lock.locked():
        raise HTTPException(status_code=409, detail="an extraction is already running")
    background.add_task(_extract_and_ingest, settings)
    return {"status": "started", "detail": "extraction running in the background"}


def _extract_and_ingest(settings: Any) -> None:
    if not _extraction_lock.acquire(blocking=False):
        log.warning("extract.skipped", reason="another extraction is already running")
        return
    try:
        legacy = [
            settings.input_dir.parent / "emails.json",
            settings.input_dir.parent / "emails1.json",
        ]
        result = extract(settings.input_dir, legacy_files=[p for p in legacy if p.is_file()])
        write_report(result, settings.report_file)
        with session_scope() as session:
            report = ingest(session, result)
        log.info("extract.done", **result.stats, **report.as_dict())
        log.info("extract.report", report="\n" + format_report(result))
    finally:
        _extraction_lock.release()
