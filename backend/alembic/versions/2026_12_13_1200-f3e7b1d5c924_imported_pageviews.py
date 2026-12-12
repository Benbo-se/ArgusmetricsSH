"""Pageviews can be imported, and say so (#53)

Revision ID: f3e7b1d5c924
Revises: e2d6a9c4b813
Create Date: 2026-12-13 12:00:00.000000

pageviews.imported_from names where a row was imported from ('matomo'), and
is NULL for everything the tracker or a server recorded. It is what lets an
import be run again for a day without counting it twice, and be taken out
again in one statement.

The usage trigger leaves imported rows out: history brought along is not
traffic this month, and a large import must not use up an account's limit.
"""
from alembic import op
import sqlalchemy as sa


revision = 'f3e7b1d5c924'
down_revision = 'e2d6a9c4b813'
branch_labels = None
depends_on = None


def _trigger(when: str) -> None:
    op.execute("DROP TRIGGER IF EXISTS pageviews_count_usage ON pageviews")
    op.execute(
        f"""
        CREATE TRIGGER pageviews_count_usage
        AFTER INSERT ON pageviews
        FOR EACH ROW
        WHEN ({when})
        EXECUTE FUNCTION argus_count_account_usage();
        """
    )


def upgrade() -> None:
    op.add_column('pageviews', sa.Column('imported_from', sa.String(length=16), nullable=True))
    _trigger("NEW.traffic_class IS NULL AND NEW.imported_from IS NULL")


def downgrade() -> None:
    _trigger("NEW.traffic_class IS NULL")
    op.drop_column('pageviews', 'imported_from')
