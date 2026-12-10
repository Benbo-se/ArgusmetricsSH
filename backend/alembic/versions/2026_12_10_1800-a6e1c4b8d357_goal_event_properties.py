"""A goal on an event can require some of its properties (#208)

Revision ID: a6e1c4b8d357
Revises: f5d9b3a7c246
Create Date: 2026-12-10 18:00:00.000000

"purchase where plan is pro" and "purchase where plan is free" are two goals
on one event. goals.event_properties holds the key and value pairs an event
must carry to convert the goal, as an object of strings; NULL is any event of
that name, as every event goal was until now.

Only adds a nullable column. The release before this one converts such a goal
on every event of its name, which is the worst it can do while the deploy
rolls forward.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = 'a6e1c4b8d357'
down_revision = 'f5d9b3a7c246'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('goals', sa.Column('event_properties', postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column('goals', 'event_properties')
