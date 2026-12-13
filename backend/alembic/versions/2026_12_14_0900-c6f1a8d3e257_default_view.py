"""A website's default view: the filters its overview opens with (#298)

Revision ID: c6f1a8d3e257
Revises: b5e9d3f7a146
Create Date: 2026-12-14 09:00:00.000000

The filters as the query string the overview itself writes, normalised by
FilterSet, so "only Sweden, only engaged" is one click to save and opening
the site shows it. NULL is no default, which is every website today.
"""
from alembic import op
import sqlalchemy as sa


revision = 'c6f1a8d3e257'
down_revision = 'b5e9d3f7a146'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('websites', sa.Column('default_view', sa.String(2048), nullable=True))


def downgrade() -> None:
    op.drop_column('websites', 'default_view')
