"""A name for each address that outlives this database, and a reason for each bounce.

``recipients.public_id`` is derived from the address - the first eight hex
characters of its SHA-256. ``recipients.id`` is a sequence number, correct here
and meaningless anywhere else: re-extract the corpus or restore from a backup
and every row gets a new one, so a reference written down last week points at a
different company today. Backfilled for every existing row, and a collision
raises rather than being papered over - at this corpus size the probability is
about one in a hundred thousand, so a collision means the assumption is wrong
rather than the row unlucky.

``sends.bounce_reason`` is the gap this exposes on the other side. The bounce
rate has been measured to four decimal places since the guard was built, and
*why* an address bounced was never recorded: `failed_recipient` parsed the RFC
3463 status code out of every DSN, returned a boolean, and discarded the rest,
so all ten bounced rows in this database carry the identical placeholder
"bounce detected via IMAP". A rate made of guessed addresses and a rate made of
a blocked sender read the same and call for opposite responses.

Not backfilled here. The DSNs are still in the mailbox and a one-off CLI pass
reads them, because filling this in needs the mailbox rather than the database
and a migration must not depend on IMAP being reachable.

Revision ID: 0010
Revises: 0009
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "recipients", sa.Column("public_id", sa.String(16), nullable=False, server_default="")
    )
    op.add_column(
        "sends", sa.Column("bounce_reason", sa.String(16), nullable=False, server_default="")
    )
    op.create_index("ix_sends_bounce_reason", "sends", ["bounce_reason"])

    _backfill_public_ids()

    # Unique only after the backfill: an index created over a column of empty
    # strings would reject the second row before anything could be filled in.
    op.create_index("ix_recipients_public_id", "recipients", ["public_id"], unique=True)


def _backfill_public_ids() -> None:
    """Give every existing recipient the id its address implies.

    Through the same function the model uses, so a row written by the migration
    and a row written by the application cannot disagree - the whole value of a
    derived identifier is that it is derived the one way.
    """
    from app.extract.validate import public_id

    connection = op.get_bind()
    rows = connection.execute(sa.text("SELECT id, email FROM recipients")).fetchall()

    seen: dict[str, str] = {}
    for row_id, email in rows:
        identifier = public_id(email)
        if identifier in seen:
            raise RuntimeError(
                f"public_id collision: {email!r} and {seen[identifier]!r} both hash to "
                f"{identifier!r}. Widen PUBLIC_ID_LENGTH rather than truncating past it."
            )
        seen[identifier] = email
        connection.execute(
            sa.text("UPDATE recipients SET public_id = :pid WHERE id = :rid"),
            {"pid": identifier, "rid": row_id},
        )


def downgrade() -> None:
    op.drop_index("ix_recipients_public_id", table_name="recipients")
    op.drop_index("ix_sends_bounce_reason", table_name="sends")
    op.drop_column("sends", "bounce_reason")
    op.drop_column("recipients", "public_id")
