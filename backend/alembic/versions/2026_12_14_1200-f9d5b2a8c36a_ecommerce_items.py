"""Order lines: a purchase of several products (#181)

Revision ID: f9d5b2a8c36a
Revises: e8c4a1f7b259
Create Date: 2026-12-14 12:00:00.000000

  ecommerce_items  one row per line of a purchase sent with items: the
                   product, how many and the unit price, with the order's
                   transaction id, currency, visitor hash and time. The
                   purchase row in ecommerce_events still holds the order's
                   total, tax and shipping and is what every revenue figure
                   sums; these rows are what Top Products sums.

Until now an event carried one product and a purchase was claimed once per
transaction id, so the second line of an order was refused as a duplicate.

Row-level security as for ecommerce_events: the tracking context inserts for
its own website and reads nothing, the team reads its websites, the public
link reads the one it shows, a job does everything (retention).
"""
import sqlalchemy as sa
from alembic import op

from app.migration_grants import grant

revision = 'f9d5b2a8c36a'
down_revision = 'e8c4a1f7b259'
branch_labels = None
depends_on = None

ME = "current_setting('app.user_email', true)"
CTX = "current_setting('app.context', true)"
SITE = "(NULLIF(current_setting('app.website_id', true), ''))::integer"
OWNER = "argus_website_owner(website_id) = " + ME
MEMBER = "argus_member_role(website_id, " + ME + ") IS NOT NULL"


def upgrade() -> None:
    op.create_table(
        'ecommerce_items',
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column('website_id', sa.Integer(),
                  sa.ForeignKey('websites.id', ondelete='CASCADE'), nullable=False),
        sa.Column('transaction_id', sa.String(length=255), nullable=False),
        sa.Column('product_id', sa.String(length=255), nullable=True),
        sa.Column('product_name', sa.String(length=500), nullable=False),
        sa.Column('product_category', sa.String(length=255), nullable=True),
        sa.Column('product_brand', sa.String(length=255), nullable=True),
        sa.Column('product_variant', sa.String(length=255), nullable=True),
        sa.Column('quantity', sa.Integer(), nullable=False, server_default=sa.text('1')),
        sa.Column('price', sa.DECIMAL(15, 2), nullable=False),
        sa.Column('currency', sa.String(length=3), nullable=False),
        sa.Column('visitor_hash', sa.String(length=64), nullable=False),
        sa.Column('timestamp', sa.DateTime(timezone=True),
                  server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('quantity > 0', name='ecommerce_items_quantity_positive'),
        sa.CheckConstraint('price >= 0', name='ecommerce_items_price_positive'),
    )
    op.create_index('idx_ecommerce_items_website_timestamp', 'ecommerce_items', ['website_id', 'timestamp'])

    op.execute("ALTER TABLE ecommerce_items ENABLE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY ecommerce_items_user_read ON ecommerce_items
        FOR SELECT USING ({CTX} = 'user' AND ({OWNER} OR {MEMBER}))
    """)
    op.execute(f"""
        CREATE POLICY ecommerce_items_public_read ON ecommerce_items
        FOR SELECT USING ({CTX} = 'public' AND website_id = {SITE})
    """)
    op.execute(f"""
        CREATE POLICY ecommerce_items_tracking_write ON ecommerce_items
        FOR INSERT WITH CHECK ({CTX} = 'tracking' AND website_id = {SITE})
    """)
    op.execute(f"""
        CREATE POLICY ecommerce_items_job_all ON ecommerce_items
        FOR ALL USING ({CTX} = 'job') WITH CHECK ({CTX} = 'job')
    """)
    grant("SELECT, INSERT, DELETE", "TABLE ecommerce_items")
    grant("USAGE, SELECT", "SEQUENCE ecommerce_items_id_seq")


def downgrade() -> None:
    op.drop_table('ecommerce_items')
