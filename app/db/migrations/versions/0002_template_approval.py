"""Templates must be sent to yourself and approved before they can be used.

Validation only ever proved a template *could* render. Nothing proved the result
was worth sending: whether the line breaks survive a real mail client, whether
the CV is attached, whether the greeting reads correctly when the domain carries
no company name. Follow-ups were worse off still - the campaign preview renders
step 0 only, so steps 1 and 2 were mailed to strangers having been read by
nobody.

Written against the frozen 0001 rather than against the models, which is the
rule that revision now carries in its docstring.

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
    # The two text columns keep their server_default rather than having it
    # stripped afterwards: SQLite cannot ALTER a column default, and the models
    # declare the same default, so schema and models agree on every dialect.
    #
    # Existing templates land unapproved, which is the intended outcome - none of
    # them has been read on a phone, and this revision exists to say so.
    op.add_column("templates", sa.Column("test_sent_at", sa.DateTime(), nullable=True))
    op.add_column(
        "templates",
        sa.Column("test_sent_to", sa.String(length=320), nullable=False, server_default=""),
    )
    op.add_column("templates", sa.Column("approved_at", sa.DateTime(), nullable=True))
    op.add_column(
        "templates",
        sa.Column("approved_hash", sa.String(length=64), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("templates", "approved_hash")
    op.drop_column("templates", "approved_at")
    op.drop_column("templates", "test_sent_to")
    op.drop_column("templates", "test_sent_at")
