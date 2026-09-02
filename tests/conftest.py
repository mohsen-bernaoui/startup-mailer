from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@pytest.fixture
def app_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """A throwaway SQLite database with the schema and default templates.

    Settings and the engine are both cached for the process lifetime, so the
    caches are cleared around each test rather than leaking a database path into
    the next one.
    """
    from app.db import engine as engine_module
    from app.sending.templates import seed_defaults
    from app.settings import get_settings

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GMAIL_USER", "tester@gmail.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcdefghijklmnop")
    monkeypatch.setenv("NOTIFY_BACKEND", "none")
    monkeypatch.setenv("TZ", "Africa/Tunis")

    get_settings.cache_clear()
    engine_module.get_engine.cache_clear()
    engine_module.get_sessionmaker.cache_clear()
    engine_module.create_all()

    with engine_module.session_scope() as session:
        seed_defaults(session)

    yield engine_module

    get_settings.cache_clear()
    engine_module.get_engine.cache_clear()
    engine_module.get_sessionmaker.cache_clear()


@pytest.fixture
def known_domains() -> frozenset[str]:
    """Domains the corpus is assumed to have produced elsewhere.

    The local-part repair only fires with this evidence, so tests that exercise
    it have to supply it explicitly.
    """
    return frozenset(
        {
            "sample-edu.eu",
            "sampleaccel.com",
            "arelia-asso.fr",
            "saia-burgess.com",
            "samplecosmetics.com",
            "sampleisp.tn",
            "gmail.com",
            "samplesys.com",
            "acmetel.com.tn",
            "samplechem.com.tn",
            "cs.sampleuni.ca",
        }
    )
