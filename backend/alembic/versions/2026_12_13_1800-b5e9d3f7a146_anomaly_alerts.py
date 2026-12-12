"""Alerts for the other anomalies: a rare country, a bot, referrer spam (#217)

Revision ID: b5e9d3f7a146
Revises: a4f8c2e6d035
Create Date: 2026-12-13 18:00:00.000000

alert_settings.anomaly_enabled switches them on, off by default: they are
about the traffic's character rather than its amount, and an owner asks for
them. anomaly_alerted_at holds when each kind last went out, as an object of
times by kind, so each keeps its own once-a-day limit.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = 'b5e9d3f7a146'
down_revision = 'a4f8c2e6d035'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('alert_settings', sa.Column(
        'anomaly_enabled', sa.Boolean(), nullable=False, server_default=sa.text('false')
    ))
    op.add_column('alert_settings', sa.Column('anomaly_alerted_at', postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column('alert_settings', 'anomaly_alerted_at')
    op.drop_column('alert_settings', 'anomaly_enabled')
