"""Index sends.template_id.

`variant_performance` joins `sends.template_id -> templates.id` and runs on
every dashboard poll; the CSV export joins the same way. The column was the only
foreign key on `sends` without an index, so both were sequential scans waiting
to become slow.

Applied while the table is empty, which makes it instant. It stops being free
after the first campaign.

Revision ID: 0004
Revises: 0003
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_sends_template_id", "sends", ["template_id"])


def downgrade() -> None:
    op.drop_index("ix_sends_template_id", table_name="sends")
