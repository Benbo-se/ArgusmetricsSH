"""A funnel can require its steps in order (#209)

Revision ID: c8a3e6d1f579
Revises: b7f2d5c9e468
Create Date: 2026-12-12 18:00:00.000000

Funnels are counted from pageviews and custom events when they are read, so
nothing is written for them any more. funnels.ordered says whether a step
counts only when it was reached after the step before it. False, the way
every funnel has been counted so far.

funnel_events stays for now: nothing writes or reads it after this release,
and the release before reads it while the deploy rolls forward.
"""
from alembic import op
import sqlalchemy as sa


revision = 'c8a3e6d1f579'
down_revision = 'b7f2d5c9e468'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('funnels', sa.Column(
        'ordered', sa.Boolean(), nullable=False, server_default=sa.text('false')
    ))


def downgrade() -> None:
    op.drop_column('funnels', 'ordered')
