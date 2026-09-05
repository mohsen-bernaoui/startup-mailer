"""Give the recorded bounces a campaign, and make the stored subjects readable.

Two repairs for data already written.

A bounce was recorded as a `Send` row with no `campaign_id`, so
`send_filters(campaign_id=...)` excluded every one of them: a campaign's bounce
rate was always 0.0%, and the funnel chart - which draws Delivered as sent minus
bounced - showed no leak between the two. Each bounce is attributed to the
campaign of the last real message sent to that address, which is the message
that bounced.

Subjects were stored as they arrive on the wire, in RFC 2047 encoded words, so
a French subject sat in the database as `=?Windows-1252?Q?R=E9ponse...`. That is
unreadable on screen and invisible to the reply classifier, which searches the
subject. They are decoded in place.

Both are data-only. No table or column changes, so there is nothing to reverse:
`downgrade` deliberately does nothing rather than re-corrupting rows that are now
correct.

Revision ID: 0006
Revises: 0005
"""

from __future__ import annotations

from collections.abc import Sequence
from email.header import decode_header, make_header

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()

    # The message that bounced is the most recent one actually sent to that
    # address. Correlated rather than joined so a recipient with several sends
    # attributes to the latest, and so a bounce with no matching send - possible
    # if the send log was ever repaired - is simply left alone.
    for column in ("campaign_id", "template_id", "step"):
        bind.execute(
            sa.text(
                f"UPDATE sends SET {column} = ("
                f"  SELECT s2.{column} FROM sends s2"
                "   WHERE s2.recipient_id = sends.recipient_id"
                "     AND s2.status = 'sent'"
                "   ORDER BY s2.sent_at DESC LIMIT 1)"
                " WHERE sends.status = 'bounced'"
                "   AND sends.campaign_id IS NULL"
                "   AND EXISTS ("
                "     SELECT 1 FROM sends s3"
                "      WHERE s3.recipient_id = sends.recipient_id AND s3.status = 'sent')"
            )
        )

    _decode_subjects(bind)


def _decode_subjects(bind: sa.engine.Connection) -> None:
    """Rewrite encoded-word subjects as text.

    Only rows that actually carry an encoded word are touched, and a subject that
    will not decode is left exactly as it is: an unreadable subject is a nuisance,
    and a subject mangled by a failed repair is a lost message.
    """
    rows = bind.execute(
        sa.text("SELECT id, subject FROM replies WHERE subject LIKE '=?%'")
    ).all()
    for reply_id, subject in rows:
        try:
            decoded = str(make_header(decode_header(subject))).strip()
        except (UnicodeDecodeError, LookupError, ValueError):
            continue
        if decoded and decoded != subject:
            bind.execute(
                sa.text("UPDATE replies SET subject = :s WHERE id = :i"),
                {"s": decoded[:2000], "i": reply_id},
            )


def downgrade() -> None:
    """Nothing. Both changes corrected data that was wrong; putting the campaign
    back to NULL and re-encoding the subjects would only restore the bug."""
