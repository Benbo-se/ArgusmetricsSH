"""Event ids are bigint (#201)

Revision ID: d7a2b9e4f368
Revises: c6f1a8d3e257
Create Date: 2026-12-14 10:00:00.000000

pageviews and the four other event hypertables numbered their rows with a
32-bit integer, which runs out at 2,147,483,647 rows a table: a busy site
over a few years, and then every insert fails. Cheap to change while the
tables are small, a long table rewrite later.

The column and its sequence both change; a sequence created AS integer
stops at the same limit whatever the column holds. None of the tables is
compressed, which is what lets TimescaleDB change a column's type. The
rewrite holds a lock on each table while it runs, which on argusmetrics.io
is seconds; an instance with hundreds of millions of rows should expect
minutes, during which the application is starting anyway.
"""
from alembic import op


revision = 'd7a2b9e4f368'
down_revision = 'c6f1a8d3e257'
branch_labels = None
depends_on = None

TABLES = ("pageviews", "custom_events", "goal_conversions", "funnel_events", "ecommerce_events")


def upgrade() -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN id TYPE bigint")
        op.execute(f"ALTER SEQUENCE {table}_id_seq AS bigint")


def downgrade() -> None:
    # Fails, as it should, on a table that has already passed the old limit.
    for table in TABLES:
        op.execute(f"ALTER SEQUENCE {table}_id_seq AS integer")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN id TYPE integer")
