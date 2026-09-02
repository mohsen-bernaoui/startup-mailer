"""The migration chain, run for real against an empty database.

Nothing exercised Alembic before this.  Every other test builds its schema with
``Base.metadata.create_all`` on SQLite, so ``alembic upgrade head`` - the only
path that runs in production - was never executed by anything, and it was
broken: revision 0002 dropped an index that revision 0001 had stopped creating,
and 0003 created a table 0001 had already created.  ``docker compose up`` failed
on the first DDL statement and the container sat in a restart loop.

These tests are cheap and they close that hole permanently: the chain must run
on an empty database, and what it leaves behind must match the models.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from app.db.models import Base

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def alembic_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    """Alembic pointed at a throwaway database.

    ``env.py`` reads the URL from application settings, so the environment is
    what has to be redirected - overriding ``sqlalchemy.url`` here would be
    ignored, exactly as it is in the container.
    """
    from app.settings import get_settings

    url = f"sqlite:///{tmp_path / 'migrated.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    get_settings.cache_clear()

    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(REPO_ROOT / "app" / "db" / "migrations"))
    config.attributes["test_url"] = url
    return config


def _url(config: Config) -> str:
    return str(config.attributes["test_url"])


class TestUpgrade:
    def test_the_chain_runs_on_an_empty_database(self, alembic_config: Config) -> None:
        """The test that was missing.  A revision referring to something an
        earlier one no longer creates fails right here."""
        command.upgrade(alembic_config, "head")

    def test_it_produces_exactly_the_tables_the_models_declare(
        self, alembic_config: Config
    ) -> None:
        command.upgrade(alembic_config, "head")
        inspector = inspect(create_engine(_url(alembic_config)))
        migrated = set(inspector.get_table_names()) - {"alembic_version"}
        assert migrated == set(Base.metadata.tables)

    def test_the_columns_match_the_models(self, alembic_config: Config) -> None:
        """A migration that creates a table with the wrong shape still 'runs'."""
        command.upgrade(alembic_config, "head")
        inspector = inspect(create_engine(_url(alembic_config)))
        for name, table in Base.metadata.tables.items():
            migrated = {c["name"] for c in inspector.get_columns(name)}
            assert migrated == {c.name for c in table.columns}, f"{name} differs"

    def test_the_uniqueness_guarantees_survive_the_migration(
        self, alembic_config: Config
    ) -> None:
        """These two partial unique indexes are the database-level backstops for
        "never send twice" and "one campaign at a time". A migration that quietly
        dropped one would leave every other test passing.
        """
        command.upgrade(alembic_config, "head")
        inspector = inspect(create_engine(_url(alembic_config)))
        assert "one_send_per_recipient_step" in {
            i["name"] for i in inspector.get_indexes("sends")
        }
        assert "one_running_campaign" in {
            i["name"] for i in inspector.get_indexes("campaigns")
        }

    def test_running_it_twice_is_a_no_op(self, alembic_config: Config) -> None:
        """A restarting container migrates on every boot."""
        command.upgrade(alembic_config, "head")
        command.upgrade(alembic_config, "head")


class TestDowngrade:
    def test_the_chain_reverses(self, alembic_config: Config) -> None:
        command.upgrade(alembic_config, "head")
        command.downgrade(alembic_config, "base")
        inspector = inspect(create_engine(_url(alembic_config)))
        assert set(inspector.get_table_names()) - {"alembic_version"} == set()
