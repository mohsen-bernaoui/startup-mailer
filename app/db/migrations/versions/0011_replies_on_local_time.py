"""Put reply timestamps on the same clock as everything else.

``Send.sent_at`` stores local wall-clock through ``models._now``.
``Reply.received_at`` stored UTC: ``parsed.astimezone(UTC).replace(tzinfo=None)``.
Both columns are ``DateTime`` without a timezone, so nothing in the schema
recorded which base a value was in, and subtracting one from the other was wrong
by the offset every single time.

On Africa/Tunis that offset is a full hour, and the arithmetic makes it obvious
in a way five days of reading the screen did not: an automatic reply that arrives
within seconds of the message measured as **minus one hour**. A reply cannot
arrive before the message it answers, and five of the ten stored replies did.

So the reader was wrong too. The dashboard's "replies, dated when they wrote"
has been an hour out since it shipped.

This shifts the rows already stored. Leaving them in UTC beside new rows in local
time would be worse than the original bug: at least a consistent error can be
corrected in one place, while a mixed column cannot be corrected at all.

Deterministic because Tunisia has observed no daylight saving since 2008, so the
offset is +01:00 for every timestamp in this table and for any plausible future
one. The conversion is done through the zone rather than by adding an hour, so a
deployment in a zone that *does* observe DST still gets the right answer per row.

Revision ID: 0011
Revises: 0010
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _shift(to_local: bool) -> None:
    """Move every ``replies.received_at`` between UTC and local wall-clock."""
    from app.settings import get_settings

    zone = get_settings().timezone
    connection = op.get_bind()
    rows = connection.execute(
        sa.text("SELECT id, received_at FROM replies WHERE received_at IS NOT NULL")
    ).fetchall()

    for row_id, stamp in rows:
        if to_local:
            moved = stamp.replace(tzinfo=UTC).astimezone(zone).replace(tzinfo=None)
        else:
            moved = stamp.replace(tzinfo=zone).astimezone(UTC).replace(tzinfo=None)
        connection.execute(
            sa.text("UPDATE replies SET received_at = :ts WHERE id = :id"),
            {"ts": moved, "id": row_id},
        )


def upgrade() -> None:
    _shift(to_local=True)


def downgrade() -> None:
    _shift(to_local=False)
