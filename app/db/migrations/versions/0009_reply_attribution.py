"""Record the Message-ID of every send, so a reply can name the message it answers.

``replies.in_reply_to`` has been captured on every reply since the replies table
existed, and matched against nothing - because there was nothing to match it to.
Sends carried a ``Message-ID`` on the wire, generated inside ``build_message``
and then thrown away.

So ``replies.send_id`` was set to the recipient's *most recent* send, which is a
reasonable guess and quietly wrong in the case that matters: a reply to the
initial message arriving after a follow-up has gone out is credited to the
follow-up. Every per-template and per-step figure inherits that error.

``sends.message_id`` closes it, and pays a second time: knowing the id of the
message we sent is also what lets a follow-up carry ``In-Reply-To``, so the
``Re:`` those subjects already use stops being cosmetic and the thread actually
groups in the recipient's client.

Not unique. A failed attempt and a dry-run row both legitimately carry none, and
a unique index over many nulls behaves differently on SQLite and Postgres.

``replies.matched_by`` says which of the three routes resolved a reply -
``in_reply_to``, ``references`` or ``recent`` - so a table built on this can
report how much of it is inference rather than presenting a guess as a fact.
Existing rows keep the empty string: they were matched by recency, and saying so
is more honest than backfilling a certainty they never had.

Revision ID: 0009
Revises: 0008
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("sends", sa.Column("message_id", sa.String(998), nullable=False,
                                     server_default=""))
    op.create_index("ix_sends_message_id", "sends", ["message_id"])
    op.add_column("replies", sa.Column("matched_by", sa.String(16), nullable=False,
                                       server_default=""))


def downgrade() -> None:
    op.drop_column("replies", "matched_by")
    op.drop_index("ix_sends_message_id", table_name="sends")
    op.drop_column("sends", "message_id")
