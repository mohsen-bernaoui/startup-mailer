"""Record whether a domain can receive mail.

Addresses were validated for syntax and for a plausible TLD, and nothing asked
the question that decides whether a message can arrive. A dead domain was found
out by bouncing, which is the most expensive way to learn it - the bounce is the
part that costs sender reputation, and enough of them in an hour pauses the
campaign.

One row per domain rather than per address: 9,222 addresses share 4,306 domains.

Its own table rather than a column on `companies` because these are different
things. A company is an organisation being applied to, of which there are twelve;
a domain check is a fact about a mail domain, of which there are four thousand,
most of them never written to.

`has_mx` is nullable and null is not "dead" - it is "not known", which always
sends. That distinction is the whole safety property.

Revision ID: 0007
Revises: 0006
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "domain_checks",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("domain", sa.String(length=255), nullable=False),
        # Nullable on purpose: NULL is "we do not know", which is not the same
        # as False and must never be treated as it.
        sa.Column("has_mx", sa.Boolean(), nullable=True),
        sa.Column("checked_at", sa.DateTime(), nullable=False),
        sa.Column("error", sa.String(length=255), nullable=False, server_default=""),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_domain_checks_domain", "domain_checks", ["domain"], unique=True)
    op.create_index("ix_domain_checks_has_mx", "domain_checks", ["has_mx"])
    op.create_index("ix_domain_checks_checked_at", "domain_checks", ["checked_at"])


def downgrade() -> None:
    op.drop_table("domain_checks")
