"""Alerts on goals: a daily target, and a goal that stops converting (#217)

Revision ID: b7f2d5c9e468
Revises: a6e1c4b8d357
Create Date: 2026-12-12 10:00:00.000000

goals.daily_target is the number of conversions in a day, in the website's
time zone, that the owner wants to hear about; NULL for none.
goals.target_alerted_on is the local date that alert last went out, so it
goes once a day. goals.quiet_alerted_at is when the goal was last reported
as having stopped. alert_settings.goal_quiet_enabled switches that report,
on by default like the silent-hour alert.

Only adds columns that are nullable or have a default. The release before
this one ignores them.
"""
from alembic import op
import sqlalchemy as sa


revision = 'b7f2d5c9e468'
down_revision = 'a6e1c4b8d357'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('goals', sa.Column('daily_target', sa.Integer(), nullable=True))
    op.add_column('goals', sa.Column('target_alerted_on', sa.Date(), nullable=True))
    op.add_column('goals', sa.Column('quiet_alerted_at', sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        'goals_daily_target_positive', 'goals', 'daily_target IS NULL OR daily_target > 0'
    )
    op.add_column('alert_settings', sa.Column(
        'goal_quiet_enabled', sa.Boolean(), nullable=False, server_default=sa.text('true')
    ))


def downgrade() -> None:
    op.drop_column('alert_settings', 'goal_quiet_enabled')
    op.drop_constraint('goals_daily_target_positive', 'goals', type_='check')
    op.drop_column('goals', 'quiet_alerted_at')
    op.drop_column('goals', 'target_alerted_on')
    op.drop_column('goals', 'daily_target')
