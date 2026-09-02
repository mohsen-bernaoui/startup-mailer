"""Initial schema.

Explicit operations, frozen. This file must never be regenerated from the
models: it is the base every later revision is written against, and a base that
tracks the models forward makes the whole chain unrunnable on a fresh database.

That is not hypothetical. This revision used to be ``Base.metadata.create_all``,
so it silently gained every later change. Revision 0002 then dropped an index
create_all had already stopped creating and the container died on the first DDL
statement:

    psycopg.errors.UndefinedObject: index "one_send_per_recipient" does not exist

0002 and 0003 were squashed into this file at that point, which was safe only
because nothing had ever migrated successfully.

The two partial unique indexes below carry the "never send twice" and "one
running campaign" guarantees. They are correctness constraints, not
optimisations; both dialect clauses must stay.

``tests/test_migrations.py`` runs this chain against an empty database and
compares the result to the models, so drift fails a test rather than a deploy.

Revision ID: 0001
Revises:
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None



def upgrade() -> None:
    op.create_table('blocklist',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('pattern', sa.String(length=320), nullable=False),
    sa.Column('kind', sa.String(length=8), nullable=False),
    sa.Column('reason', sa.String(length=255), nullable=False),
    sa.Column('source', sa.String(length=16), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_blocklist_pattern'), 'blocklist', ['pattern'], unique=True)
    op.create_index(op.f('ix_blocklist_source'), 'blocklist', ['source'], unique=False)
    op.create_table('daily_counter',
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('count', sa.Integer(), nullable=False),
    sa.PrimaryKeyConstraint('day')
    )
    op.create_table('events',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('ts', sa.DateTime(), nullable=False),
    sa.Column('level', sa.String(length=16), nullable=False),
    sa.Column('kind', sa.String(length=64), nullable=False),
    sa.Column('message', sa.Text(), nullable=False),
    sa.Column('payload', sa.JSON(), nullable=False),
    sa.Column('notified', sa.Boolean(), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_events_kind'), 'events', ['kind'], unique=False)
    op.create_index(op.f('ix_events_level'), 'events', ['level'], unique=False)
    op.create_index(op.f('ix_events_ts'), 'events', ['ts'], unique=False)
    op.create_table('sources',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('filename', sa.String(length=512), nullable=False),
    sa.Column('sha256', sa.String(length=64), nullable=False),
    sa.Column('kind', sa.String(length=16), nullable=False),
    sa.Column('duplicate_of', sa.String(length=512), nullable=True),
    sa.Column('extracted_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('counts', sa.JSON(), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_sources_filename'), 'sources', ['filename'], unique=True)
    op.create_table('templates',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=64), nullable=False),
    sa.Column('variant', sa.String(length=16), nullable=False),
    sa.Column('subject', sa.Text(), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('step', sa.Integer(), nullable=False),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name')
    )
    op.create_table('campaigns',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=128), nullable=False),
    sa.Column('template_id', sa.Integer(), nullable=True),
    sa.Column('state', sa.String(length=16), nullable=False),
    sa.Column('dry_run', sa.Boolean(), nullable=False),
    sa.Column('ab_test', sa.Boolean(), nullable=False),
    sa.Column('previewed_at', sa.DateTime(), nullable=True),
    sa.Column('queue_built_at', sa.DateTime(), nullable=True),
    sa.Column('approved_at', sa.DateTime(), nullable=True),
    sa.Column('finished_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('last_error', sa.Text(), nullable=False),
    sa.ForeignKeyConstraint(['template_id'], ['templates.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_campaigns_state'), 'campaigns', ['state'], unique=False)
    op.create_index('one_running_campaign', 'campaigns', ['state'], unique=True, postgresql_where=sa.text("state = 'running'"), sqlite_where=sa.text("state = 'running'"))
    op.create_table('recipients',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('email', sa.String(length=320), nullable=False),
    sa.Column('source_id', sa.Integer(), nullable=True),
    sa.Column('domain', sa.String(length=255), nullable=False),
    sa.Column('local_part', sa.String(length=64), nullable=False),
    sa.Column('quality', sa.String(length=16), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('raw', sa.Text(), nullable=False),
    sa.Column('repair_rule', sa.String(length=255), nullable=False),
    sa.Column('suspect_reason', sa.String(length=64), nullable=False),
    sa.Column('triage_note', sa.Text(), nullable=False),
    sa.Column('optout_phrase', sa.String(length=255), nullable=False),
    sa.Column('first_seen', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.ForeignKeyConstraint(['source_id'], ['sources.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_recipients_domain'), 'recipients', ['domain'], unique=False)
    op.create_index(op.f('ix_recipients_email'), 'recipients', ['email'], unique=True)
    op.create_index(op.f('ix_recipients_local_part'), 'recipients', ['local_part'], unique=False)
    op.create_index(op.f('ix_recipients_quality'), 'recipients', ['quality'], unique=False)
    op.create_index(op.f('ix_recipients_source_id'), 'recipients', ['source_id'], unique=False)
    op.create_index(op.f('ix_recipients_status'), 'recipients', ['status'], unique=False)
    op.create_index('ix_recipients_status_quality', 'recipients', ['status', 'quality'], unique=False)
    op.create_table('campaign_schedules',
    sa.Column('campaign_id', sa.Integer(), nullable=False),
    sa.Column('daily_quota', sa.Integer(), nullable=False),
    sa.Column('window_start', sa.String(length=5), nullable=False),
    sa.Column('window_end', sa.String(length=5), nullable=False),
    sa.Column('weekdays', sa.String(length=32), nullable=False),
    sa.Column('delay_seconds', sa.Integer(), nullable=False),
    sa.Column('jitter', sa.Float(), nullable=False),
    sa.Column('batch_size', sa.Integer(), nullable=False),
    sa.Column('batch_pause_minutes', sa.Integer(), nullable=False),
    sa.Column('per_domain_cap', sa.Integer(), nullable=False),
    sa.Column('start_date', sa.Date(), nullable=True),
    sa.Column('timezone', sa.String(length=64), nullable=False),
    sa.CheckConstraint('batch_size >= 1', name='batch_positive'),
    sa.CheckConstraint('daily_quota >= 1', name='quota_positive'),
    sa.CheckConstraint('delay_seconds >= 30', name='delay_floor'),
    sa.ForeignKeyConstraint(['campaign_id'], ['campaigns.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('campaign_id')
    )
    op.create_table('campaign_selections',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('campaign_id', sa.Integer(), nullable=False),
    sa.Column('mode', sa.String(length=24), nullable=False),
    sa.Column('payload', sa.JSON(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.ForeignKeyConstraint(['campaign_id'], ['campaigns.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_campaign_selections_campaign_id'), 'campaign_selections', ['campaign_id'], unique=False)
    op.create_table('followups',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('recipient_id', sa.Integer(), nullable=False),
    sa.Column('campaign_id', sa.Integer(), nullable=True),
    sa.Column('step', sa.Integer(), nullable=False),
    sa.Column('due_at', sa.DateTime(), nullable=False),
    sa.Column('sent_at', sa.DateTime(), nullable=True),
    sa.Column('cancelled_at', sa.DateTime(), nullable=True),
    sa.Column('cancel_reason', sa.String(length=64), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['campaign_id'], ['campaigns.id'], ),
    sa.ForeignKeyConstraint(['recipient_id'], ['recipients.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('recipient_id', 'step', name='one_followup_per_step')
    )
    op.create_index(op.f('ix_followups_due_at'), 'followups', ['due_at'], unique=False)
    op.create_index(op.f('ix_followups_recipient_id'), 'followups', ['recipient_id'], unique=False)
    op.create_table('queue',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('campaign_id', sa.Integer(), nullable=False),
    sa.Column('recipient_id', sa.Integer(), nullable=False),
    sa.Column('template_id', sa.Integer(), nullable=True),
    sa.Column('position', sa.Integer(), nullable=False),
    sa.Column('state', sa.String(length=16), nullable=False),
    sa.Column('note', sa.String(length=255), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('processed_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['campaign_id'], ['campaigns.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['recipient_id'], ['recipients.id'], ),
    sa.ForeignKeyConstraint(['template_id'], ['templates.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('campaign_id', 'recipient_id', name='one_entry_per_recipient_per_campaign')
    )
    op.create_index(op.f('ix_queue_campaign_id'), 'queue', ['campaign_id'], unique=False)
    op.create_index('ix_queue_campaign_state_position', 'queue', ['campaign_id', 'state', 'position'], unique=False)
    op.create_index(op.f('ix_queue_recipient_id'), 'queue', ['recipient_id'], unique=False)
    op.create_index(op.f('ix_queue_state'), 'queue', ['state'], unique=False)
    op.create_table('recipient_sources',
    sa.Column('recipient_id', sa.Integer(), nullable=False),
    sa.Column('source_id', sa.Integer(), nullable=False),
    sa.Column('quality', sa.String(length=16), nullable=False),
    sa.ForeignKeyConstraint(['recipient_id'], ['recipients.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['source_id'], ['sources.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('recipient_id', 'source_id')
    )
    op.create_index('ix_recipient_sources_source', 'recipient_sources', ['source_id', 'quality'], unique=False)
    op.create_table('sends',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('recipient_id', sa.Integer(), nullable=False),
    sa.Column('campaign_id', sa.Integer(), nullable=True),
    sa.Column('template_id', sa.Integer(), nullable=True),
    sa.Column('step', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('smtp_response', sa.Text(), nullable=False),
    sa.Column('sent_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['campaign_id'], ['campaigns.id'], ),
    sa.ForeignKeyConstraint(['recipient_id'], ['recipients.id'], ),
    sa.ForeignKeyConstraint(['template_id'], ['templates.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_sends_campaign_id'), 'sends', ['campaign_id'], unique=False)
    op.create_index(op.f('ix_sends_recipient_id'), 'sends', ['recipient_id'], unique=False)
    op.create_index(op.f('ix_sends_sent_at'), 'sends', ['sent_at'], unique=False)
    op.create_index(op.f('ix_sends_status'), 'sends', ['status'], unique=False)
    op.create_index('one_send_per_recipient_step', 'sends', ['recipient_id', 'step'], unique=True, postgresql_where=sa.text("status = 'sent'"), sqlite_where=sa.text("status = 'sent'"))


def downgrade() -> None:
    op.drop_index('one_send_per_recipient_step', table_name='sends', postgresql_where=sa.text("status = 'sent'"), sqlite_where=sa.text("status = 'sent'"))
    op.drop_index(op.f('ix_sends_status'), table_name='sends')
    op.drop_index(op.f('ix_sends_sent_at'), table_name='sends')
    op.drop_index(op.f('ix_sends_recipient_id'), table_name='sends')
    op.drop_index(op.f('ix_sends_campaign_id'), table_name='sends')
    op.drop_table('sends')
    op.drop_index('ix_recipient_sources_source', table_name='recipient_sources')
    op.drop_table('recipient_sources')
    op.drop_index(op.f('ix_queue_state'), table_name='queue')
    op.drop_index(op.f('ix_queue_recipient_id'), table_name='queue')
    op.drop_index('ix_queue_campaign_state_position', table_name='queue')
    op.drop_index(op.f('ix_queue_campaign_id'), table_name='queue')
    op.drop_table('queue')
    op.drop_index(op.f('ix_followups_recipient_id'), table_name='followups')
    op.drop_index(op.f('ix_followups_due_at'), table_name='followups')
    op.drop_table('followups')
    op.drop_index(op.f('ix_campaign_selections_campaign_id'), table_name='campaign_selections')
    op.drop_table('campaign_selections')
    op.drop_table('campaign_schedules')
    op.drop_index('ix_recipients_status_quality', table_name='recipients')
    op.drop_index(op.f('ix_recipients_status'), table_name='recipients')
    op.drop_index(op.f('ix_recipients_source_id'), table_name='recipients')
    op.drop_index(op.f('ix_recipients_quality'), table_name='recipients')
    op.drop_index(op.f('ix_recipients_local_part'), table_name='recipients')
    op.drop_index(op.f('ix_recipients_email'), table_name='recipients')
    op.drop_index(op.f('ix_recipients_domain'), table_name='recipients')
    op.drop_table('recipients')
    op.drop_index('one_running_campaign', table_name='campaigns', postgresql_where=sa.text("state = 'running'"), sqlite_where=sa.text("state = 'running'"))
    op.drop_index(op.f('ix_campaigns_state'), table_name='campaigns')
    op.drop_table('campaigns')
    op.drop_table('templates')
    op.drop_index(op.f('ix_sources_filename'), table_name='sources')
    op.drop_table('sources')
    op.drop_index(op.f('ix_events_ts'), table_name='events')
    op.drop_index(op.f('ix_events_level'), table_name='events')
    op.drop_index(op.f('ix_events_kind'), table_name='events')
    op.drop_table('events')
    op.drop_table('daily_counter')
    op.drop_index(op.f('ix_blocklist_source'), table_name='blocklist')
    op.drop_index(op.f('ix_blocklist_pattern'), table_name='blocklist')
    op.drop_table('blocklist')
