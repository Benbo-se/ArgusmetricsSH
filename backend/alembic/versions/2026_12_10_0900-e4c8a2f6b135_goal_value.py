"""A goal can carry a fixed value (#208)

Revision ID: e4c8a2f6b135
Revises: d9b3f7c5e024
Create Date: 2026-12-10 09:00:00.000000

A site without a shop has no orders to measure a goal by, only the owner's
own idea of what a lead or a booking is worth. A goal may now say so: a
value per conversion and the currency it is in. The goals page multiplies.

Both or neither, held by a check constraint, and a value is positive. Only
adds nullable columns and a constraint every existing row satisfies, so the
release before this one reads the table as it did.
"""
from alembic import op
import sqlalchemy as sa


revision = 'e4c8a2f6b135'
down_revision = 'd9b3f7c5e024'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('goals', sa.Column('value', sa.Numeric(12, 2), nullable=True))
    op.add_column('goals', sa.Column('currency', sa.String(length=3), nullable=True))
    op.create_check_constraint(
        'goals_value_with_currency',
        'goals',
        '(value IS NULL) = (currency IS NULL) AND (value IS NULL OR value > 0)',
    )


def downgrade() -> None:
    op.drop_constraint('goals_value_with_currency', 'goals', type_='check')
    op.drop_column('goals', 'currency')
    op.drop_column('goals', 'value')
