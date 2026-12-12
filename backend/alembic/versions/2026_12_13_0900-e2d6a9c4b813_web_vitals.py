"""Page speed: the Core Web Vitals, from an optional script (#228)

Revision ID: e2d6a9c4b813
Revises: d9b4f7e2a681
Create Date: 2026-12-13 09:00:00.000000

  web_vitals   one row per page load that reported: the page, a device type
               worked out from the screen width, and four numbers (LCP, INP
               and TTFB in milliseconds, CLS as a ratio). No visitor hash and
               no other identifier, so nothing ties one row to another or to
               a pageview: it can only ever be read as a distribution.

Row-level security as for pageviews: the tracking context may insert and
not read, the team reads its own websites, a job may do everything (the
nightly retention purge). The public share link has no policy.

Written only by sites that add vitals.min.js beside the tracker.
"""
import sqlalchemy as sa
from alembic import op

from app.migration_grants import grant

revision = 'e2d6a9c4b813'
down_revision = 'd9b4f7e2a681'
branch_labels = None
depends_on = None

ME = "current_setting('app.user_email', true)"
CTX = "current_setting('app.context', true)"
OWNER = "argus_website_owner(website_id) = " + ME
MEMBER = "argus_member_role(website_id, " + ME + ") IS NOT NULL"


def upgrade() -> None:
    op.create_table(
        'web_vitals',
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column('website_id', sa.Integer(),
                  sa.ForeignKey('websites.id', ondelete='CASCADE'), nullable=False),
        sa.Column('path', sa.String(length=2048), nullable=False),
        sa.Column('device_type', sa.String(length=16), nullable=True),
        sa.Column('lcp_ms', sa.Integer(), nullable=True),
        sa.Column('inp_ms', sa.Integer(), nullable=True),
        sa.Column('ttfb_ms', sa.Integer(), nullable=True),
        sa.Column('cls', sa.Numeric(8, 4), nullable=True),
        sa.Column('timestamp', sa.DateTime(timezone=True),
                  server_default=sa.text('now()'), nullable=False),
    )
    op.create_index('idx_web_vitals_website_timestamp', 'web_vitals', ['website_id', 'timestamp'])

    op.execute("ALTER TABLE web_vitals ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY web_vitals_user_read ON web_vitals
        FOR SELECT
        USING ({CTX} = 'user' AND ({OWNER} OR {MEMBER}))
        """
    )
    op.execute(
        f"""
        CREATE POLICY web_vitals_tracking_write ON web_vitals
        FOR INSERT
        WITH CHECK ({CTX} = 'tracking')
        """
    )
    op.execute(
        f"""
        CREATE POLICY web_vitals_job_all ON web_vitals
        FOR ALL
        USING ({CTX} = 'job')
        WITH CHECK ({CTX} = 'job')
        """
    )
    grant("SELECT, INSERT, DELETE", "TABLE web_vitals")
    grant("USAGE, SELECT", "SEQUENCE web_vitals_id_seq")


def downgrade() -> None:
    op.drop_table('web_vitals')
