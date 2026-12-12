"""A blocking rule can leave out what is already stored (#221)

Revision ID: d9b4f7e2a681
Revises: c8a3e6d1f579
Create Date: 2026-12-12 20:00:00.000000

A rule acted only on what arrived after it. Now, for a country, a page, a
referrer or a hostname, it can also label the matching pageviews already
stored: traffic_class = 'rule:<id>', which counted() leaves out whatever the
hosting setting says. Deleting the rule takes the label off again, so it is
undone and nothing is deleted. An address rule cannot: no address is stored.

block_rules.history_labelled says how many earlier pageviews the rule
labelled, for the line under it on the settings page.
"""
from alembic import op
import sqlalchemy as sa


revision = 'd9b4f7e2a681'
down_revision = 'c8a3e6d1f579'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('block_rules', sa.Column(
        'history_labelled', sa.BigInteger(), nullable=False, server_default=sa.text('0')
    ))


def downgrade() -> None:
    # The labels go with the column: a row labelled by a rule counts again.
    op.execute("UPDATE pageviews SET traffic_class = NULL WHERE traffic_class LIKE 'rule:%'")
    op.drop_column('block_rules', 'history_labelled')
