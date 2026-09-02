"""Record what was decided in triage, not just a note about it.

A triage decision was stored only as free prose in ``triage_note`` ("rejected in
triage", "approved manually"). That made the decision unqueryable: asking "show
me the addresses I dropped, so I can put one back" meant pattern matching on a
sentence, and the sentence is user-editable.

Existing rows are backfilled from the two facts that are reliable: a reviewed
address has a note, and a dropped one is additionally ``blocked``.

Written against the frozen 0001/0002 chain.

Revision ID: 0003
Revises: 0002
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "recipients",
        sa.Column("triage_decision", sa.String(length=16), nullable=False, server_default=""),
    )
    # Backfill. `blocked` plus a note is a drop; a note without it is a keep or a
    # correction, and those two are not distinguishable from the old data, so
    # they land as `kept` rather than being guessed at individually. Nothing in
    # the product treats kept and fixed differently once the address is clean.
    op.execute(
        "UPDATE recipients SET triage_decision = 'dropped' "
        "WHERE triage_note <> '' AND status = 'blocked'"
    )
    op.execute(
        "UPDATE recipients SET triage_decision = 'kept' "
        "WHERE triage_note <> '' AND status <> 'blocked'"
    )
    op.create_index("ix_recipients_triage_decision", "recipients", ["triage_decision"])


def downgrade() -> None:
    op.drop_index("ix_recipients_triage_decision", table_name="recipients")
    op.drop_column("recipients", "triage_decision")
