"""Alerts when traffic stops, and alerts to a webhook (#217)

Three columns on alert_settings:

  drop_enabled           whether a silent hour is reported. On by default for
                         a website that has alerts on: an hour with no
                         pageviews where there are always some is how an
                         owner finds out the tracker fell off the site.
  last_drop_alerted_at   the drop alert's own cooldown, apart from the spike's,
                         so a busy morning does not silence the report of a
                         dead afternoon.
  webhook_url            where alerts are also posted, as JSON. Empty for
                         nearly everyone.

All three are catalogue changes: nullable, or NOT NULL with a constant
default. The table's policies already cover the row.

Revision ID: d9b3f7c5e024
Revises: c8a2e6b4d913
Create Date: 2026-12-06 18:00:00.000000

"""
import sqlalchemy as sa
from alembic import op


revision = 'd9b3f7c5e024'
down_revision = 'c8a2e6b4d913'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'alert_settings',
        sa.Column('drop_enabled', sa.Boolean(), nullable=False, server_default=sa.text('true')),
    )
    op.add_column(
        'alert_settings',
        sa.Column('last_drop_alerted_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        'alert_settings',
        sa.Column('webhook_url', sa.String(length=500), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('alert_settings', 'webhook_url')
    op.drop_column('alert_settings', 'last_drop_alerted_at')
    op.drop_column('alert_settings', 'drop_enabled')
