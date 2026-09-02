"""Audit fixes: per-step send uniqueness, many-to-many provenance, queue freshness.

Four changes, each closing a defect found by executing the code rather than
reading it:

* ``one_send_per_recipient`` keyed on ``recipient_id`` alone made every follow-up
  violate it *after* the mail had already been delivered, rolling back
  ``followups.sent_at`` and re-sending on the next tick. Re-keyed on
  ``(recipient_id, step)``.
* ``recipients.source_id`` could only record one file, but 51% of this corpus's
  addresses appear in several, so "select this whole file" silently returned a
  subset. ``recipient_sources`` records real membership.
* ``campaigns.queue_built_at`` lets approval refuse a queue built before the last
  selection change.
* ``queue.template_id`` carries the A/B variant chosen at materialisation.

Revision ID: 0002
Revises: 0001
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # --- send uniqueness is per message, not per person ---------------------
    op.drop_index("one_send_per_recipient", table_name="sends")
    op.create_index(
        "one_send_per_recipient_step",
        "sends",
        ["recipient_id", "step"],
        unique=True,
        postgresql_where=sa.text("status = 'sent'"),
        sqlite_where=sa.text("status = 'sent'"),
    )

    # --- real many-to-many provenance ---------------------------------------
    op.create_table(
        "recipient_sources",
        sa.Column(
            "recipient_id",
            sa.Integer(),
            sa.ForeignKey("recipients.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "source_id",
            sa.Integer(),
            sa.ForeignKey("sources.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("quality", sa.String(length=16), nullable=False, server_default="clean"),
    )
    op.create_index(
        "ix_recipient_sources_source", "recipient_sources", ["source_id", "quality"]
    )
    # Seed membership from the existing single-source attribution so the table is
    # never empty before the next extraction runs.
    op.execute(
        """
        INSERT INTO recipient_sources (recipient_id, source_id, quality)
        SELECT id, source_id, quality FROM recipients WHERE source_id IS NOT NULL
        """
    )

    # --- new columns ---------------------------------------------------------
    op.add_column("campaigns", sa.Column("queue_built_at", sa.DateTime(), nullable=True))
    op.add_column(
        "campaigns",
        sa.Column("ab_test", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("queue", sa.Column("template_id", sa.Integer(), nullable=True))
    op.create_foreign_key("fk_queue_template", "queue", "templates", ["template_id"], ["id"])
    op.add_column(
        "followups", sa.Column("attempts", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column(
        "recipients",
        sa.Column("optout_phrase", sa.String(length=255), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("recipients", "optout_phrase")
    op.drop_column("followups", "attempts")
    op.drop_constraint("fk_queue_template", "queue", type_="foreignkey")
    op.drop_column("queue", "template_id")
    op.drop_column("campaigns", "ab_test")
    op.drop_column("campaigns", "queue_built_at")
    op.drop_index("ix_recipient_sources_source", table_name="recipient_sources")
    op.drop_table("recipient_sources")
    op.drop_index("one_send_per_recipient_step", table_name="sends")
    op.create_index(
        "one_send_per_recipient",
        "sends",
        ["recipient_id"],
        unique=True,
        postgresql_where=sa.text("status = 'sent'"),
        sqlite_where=sa.text("status = 'sent'"),
    )
