"""Count failed delivery attempts, so an alert can be retried and then given up on.

``events.notified`` was set the moment an alert was handed to the dispatcher,
before anything tried to send it. DNS went down inside the container; the reply
scan failed and recorded a ``high`` event saying so; the alert about it was sent
over SMTP, which needed the same DNS, and failed. The event stayed marked
notified for ever and nothing retried it.

Marking on delivery instead means a failure has to be counted somewhere, or a
channel that is genuinely misconfigured retries every sixty seconds for the life
of the process. This column is that count, and it also gives "could not be
delivered" a name: ``notified is false and notify_attempts >= 5``.

No backfill. Existing rows are all ``notified`` already or old enough that
re-announcing them would be noise, and zero is the right starting count either
way.

Revision ID: 0008
Revises: 0007
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "events",
        sa.Column("notify_attempts", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("events", "notify_attempts")
