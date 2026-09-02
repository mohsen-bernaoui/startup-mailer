"""Blacklist table.

Replaces a split that made blacklisting invisible: a ``BLOCKED`` recipient
status honoured when a selection was resolved, and ``data/suppression.txt``
honoured only by the worker at the instant of sending. An address you excluded
still looked selectable, still counted toward the selection, still entered the
queue and still appeared in the list you approved.

Existing suppression files are imported by the application on first boot, so
nothing already excluded is lost.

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
    op.create_table(
        "blocklist",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("pattern", sa.String(length=320), nullable=False, unique=True),
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column("reason", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("source", sa.String(length=16), nullable=False, server_default="manual"),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_blocklist_pattern", "blocklist", ["pattern"], unique=True)
    op.create_index("ix_blocklist_source", "blocklist", ["source"])


def downgrade() -> None:
    op.drop_index("ix_blocklist_source", table_name="blocklist")
    op.drop_index("ix_blocklist_pattern", table_name="blocklist")
    op.drop_table("blocklist")
