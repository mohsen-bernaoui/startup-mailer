"""The "re-scan" button: the background job behind POST /api/sources/extract."""

from __future__ import annotations

from app.api import routes_sources
from app.settings import get_settings


def test_a_successful_extraction_reports_no_error(app_db, tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    rows = "company;email\nAcme;jobs@acme.example.com\n"
    (inputs / "list.csv").write_text(rows, encoding="utf-8")
    monkeypatch.setenv("INPUT_DIR", str(inputs))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()

    routes_sources._extract_and_ingest(get_settings())

    status = routes_sources.extraction_status()
    assert status["error"] == ""
    assert status["stats"]["created"] == 1
