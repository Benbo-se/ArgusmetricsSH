"""A goal can be a page, not only an event (#208)

Revision ID: b3f5d8a1e47c
Revises: a1e4c7f9d02b
Create Date: 2026-12-06 10:00:00.000000

Until now a goal was the name of a custom event, so counting "reached the
thank-you page" meant adding a line of JavaScript to that page. A goal can
now carry a path pattern instead ("/tack", "/order/*/done"), and a pageview
that matches it is a conversion.

One or the other: a goal has an event name or a path pattern. The check
constraint says so in the database, where a new code path cannot forget it.

Only adds: a nullable column, a relaxed NOT NULL and a constraint every
existing row already satisfies. The release before this one reads the table
as it did.
"""
from alembic import op
import sqlalchemy as sa


revision = 'b3f5d8a1e47c'
down_revision = 'a1e4c7f9d02b'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('goals', sa.Column('path_pattern', sa.String(length=500), nullable=True))
    op.alter_column('goals', 'event_name', existing_type=sa.String(length=255), nullable=True)
    op.create_check_constraint(
        'goals_event_or_path',
        'goals',
        '(event_name IS NOT NULL) <> (path_pattern IS NOT NULL)',
    )


def downgrade() -> None:
    op.drop_constraint('goals_event_or_path', 'goals', type_='check')
    # A page goal has no event name to go back to, and its conversions mean
    # nothing without the pattern.
    op.execute("DELETE FROM goals WHERE event_name IS NULL")
    op.alter_column('goals', 'event_name', existing_type=sa.String(length=255), nullable=False)
    op.drop_column('goals', 'path_pattern')
