"""Initial schema.

Built straight from the model metadata rather than hand-transcribed: at revision
one the two are identical by definition, and transcribing thirteen tables by hand
only creates opportunities for them to drift.

The partial unique indexes that carry the duplicate-send and single-running-
campaign guarantees are declared on the models, so ``create_all`` creates them
here too.

**Adding a revision after this one requires freezing this file first.**  This
migration tracks the models forward, so a later revision written against the
schema *as it was* can never run on a fresh database.  That is not hypothetical:
revisions 0002 and 0003 existed and did exactly this - 0002 dropped an index
``create_all`` had already stopped creating, and 0003 created a table it had
already created, so ``alembic upgrade head`` failed on the first DDL statement
and the container could not boot at all.  Both were squashed into this file,
which is safe here only because nothing had ever successfully migrated.

So: before writing 0002, replace the ``create_all`` below with explicit
``op.create_table``/``op.create_index`` calls (``alembic revision --autogenerate``
against an empty database emits them), and keep the partial ``postgresql_where``
clauses - they are correctness guarantees, not optimisations.
``tests/test_migrations.py`` runs the whole chain against an empty database and
fails if this rule is broken.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from app.db.models import Base

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    Base.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind())
