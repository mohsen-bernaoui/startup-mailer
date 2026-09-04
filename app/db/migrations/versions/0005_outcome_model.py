"""Companies, replies, and the applications they belong to.

Everything the product recorded stopped at "sent". `RecipientStatus` ended at
`replied`, there was no object for a reply, and the event it wrote read "check
your inbox" - which is the product handing the job back to Gmail at the moment
it gets interesting.

Four tables. `companies` gives `per_domain_cap` a thing to cap. `replies` keeps
what was actually said, so a refusal can be told from an invitation and a
misclassification can be argued with. `applications` is one conversation per
company, with how far it got and how it ended kept in separate columns.
`stage_changes` records only the moves, because the sends and replies already
hold the rest of the history and a third copy would be free to disagree.

Additive: four new tables and one nullable column. Nothing existing is dropped
or rewritten, so it is safe to apply while a campaign is running.

The backfill is deliberately conservative. It creates a company per distinct
domain of a recipient that has actually been written to, and an application for
each - the ones that were contacted before this table existed. Recipients that
were never mailed get neither, because there is no conversation to record.

Revision ID: 0005
Revises: 0004
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "companies",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("domain", sa.String(length=255), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_companies_domain", "companies", ["domain"], unique=True)

    # Batch mode: SQLite cannot ALTER a constraint onto an existing table, and
    # the test database is SQLite while production is Postgres. On Postgres this
    # emits the plain ALTER it would have anyway.
    with op.batch_alter_table("recipients") as batch:
        batch.add_column(sa.Column("company_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_recipients_company_id", "companies", ["company_id"], ["id"]
        )
    op.create_index("ix_recipients_company_id", "recipients", ["company_id"])

    op.create_table(
        "replies",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("recipient_id", sa.Integer(), nullable=True),
        sa.Column("send_id", sa.Integer(), nullable=True),
        sa.Column("from_email", sa.String(length=320), nullable=False),
        sa.Column("message_id", sa.String(length=998), nullable=False),
        sa.Column("in_reply_to", sa.String(length=998), nullable=False, server_default=""),
        sa.Column("subject", sa.Text(), nullable=False, server_default=""),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("kind", sa.String(length=16), nullable=False, server_default="unknown"),
        sa.Column("kind_reason", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.Column("handled_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["recipient_id"], ["recipients.id"]),
        sa.ForeignKeyConstraint(["send_id"], ["sends.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_replies_recipient_id", "replies", ["recipient_id"])
    op.create_index("ix_replies_send_id", "replies", ["send_id"])
    op.create_index("ix_replies_from_email", "replies", ["from_email"])
    # Unique: the mailbox is re-read every fifteen minutes, and a reply already
    # stored must be recognised rather than filed again.
    op.create_index("ix_replies_message_id", "replies", ["message_id"], unique=True)
    op.create_index("ix_replies_kind", "replies", ["kind"])
    op.create_index("ix_replies_received_at", "replies", ["received_at"])
    op.create_index("ix_replies_handled_at", "replies", ["handled_at"])

    op.create_table(
        "applications",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(length=16), nullable=False, server_default="contacted"),
        sa.Column("outcome", sa.String(length=16), nullable=False, server_default=""),
        sa.Column("stage_source", sa.String(length=8), nullable=False, server_default="inferred"),
        sa.Column("opened_at", sa.DateTime(), nullable=False),
        sa.Column("last_activity_at", sa.DateTime(), nullable=False),
        sa.Column("closed_at", sa.DateTime(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=False, server_default=""),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    # One conversation per company - the constraint, not a convention.
    op.create_index("ix_applications_company_id", "applications", ["company_id"], unique=True)
    op.create_index("ix_applications_stage", "applications", ["stage"])
    op.create_index("ix_applications_outcome", "applications", ["outcome"])
    op.create_index("ix_applications_opened_at", "applications", ["opened_at"])
    op.create_index(
        "ix_applications_last_activity_at", "applications", ["last_activity_at"]
    )

    op.create_table(
        "stage_changes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("application_id", sa.Integer(), nullable=False),
        sa.Column("from_stage", sa.String(length=16), nullable=False, server_default=""),
        sa.Column("to_stage", sa.String(length=16), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False, server_default=""),
        sa.Column("source", sa.String(length=8), nullable=False, server_default="inferred"),
        sa.Column("reason", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("reply_id", sa.Integer(), nullable=True),
        sa.Column("changed_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["application_id"], ["applications.id"]),
        sa.ForeignKeyConstraint(["reply_id"], ["replies.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_stage_changes_application_id", "stage_changes", ["application_id"])
    op.create_index("ix_stage_changes_reply_id", "stage_changes", ["reply_id"])
    op.create_index("ix_stage_changes_changed_at", "stage_changes", ["changed_at"])

    _backfill()


def _backfill() -> None:
    """Give the addresses already written to a company and an application.

    Names are left empty here rather than guessed in SQL: `company_from_domain`
    is Python, it knows about consumer domains and infrastructure subdomains,
    and the application would rather show a bare domain than a confidently wrong
    name. The first pass of the resolver fills them in.
    """
    bind = op.get_bind()

    bind.execute(
        sa.text(
            "INSERT INTO companies (domain, name) "
            "SELECT DISTINCT r.domain, '' FROM recipients r "
            "WHERE r.status IN ('sent', 'replied', 'bounced') AND r.domain <> ''"
        )
    )
    bind.execute(
        sa.text(
            "UPDATE recipients SET company_id = "
            "(SELECT c.id FROM companies c WHERE c.domain = recipients.domain) "
            "WHERE status IN ('sent', 'replied', 'bounced')"
        )
    )
    # `opened_at` is the first message actually sent to anyone at the company,
    # not today: an application backfilled with today's date would read as new
    # work and would age wrongly under the silence sweep.
    bind.execute(
        sa.text(
            "INSERT INTO applications "
            "  (company_id, stage, outcome, stage_source, opened_at, last_activity_at, notes) "
            "SELECT c.id, 'contacted', '', 'inferred', "
            "       MIN(s.sent_at), MAX(s.sent_at), '' "
            "FROM companies c "
            "JOIN recipients r ON r.company_id = c.id "
            "JOIN sends s ON s.recipient_id = r.id AND s.status = 'sent' "
            "GROUP BY c.id"
        )
    )


def downgrade() -> None:
    op.drop_table("stage_changes")
    op.drop_table("applications")
    op.drop_table("replies")
    op.drop_index("ix_recipients_company_id", table_name="recipients")
    with op.batch_alter_table("recipients") as batch:
        batch.drop_constraint("fk_recipients_company_id", type_="foreignkey")
        batch.drop_column("company_id")
    op.drop_index("ix_companies_domain", table_name="companies")
    op.drop_table("companies")
