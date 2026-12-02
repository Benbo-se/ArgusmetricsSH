"""Whether anyone did anything on a pageview (#298)

A pageview says a page was opened. It does not say by whom, and a flood of
automated visits through rented household addresses passes every check the
collection makes: the address is not a hosting provider's, the user agent is
an ordinary Chrome, the script runs. On one site that was 1,182 of a week's
1,196 visitors.

What they do not do is touch anything. So the tracker now reports, once per
pageview, that a person did: a key, a pointer, a touch, a scroll, on a page
that was visible. One bit, about one pageview. Not which key, not where the
pointer was, not when, and nothing that carries over to the next page.

  pageviews.engaged        true when the report came. NULL otherwise, which
                           is every row before this and every row from a
                           tracker that has not been updated. Nullable and
                           without a default, so the hypertable is not
                           rewritten. No index: it only narrows a scan that
                           is already bounded by website and time.

  argus_mark_engaged(website, visitor hash, path)
                           sets it, on the newest pageview of that visitor on
                           that path within thirty minutes. SECURITY DEFINER
                           for the reason argus_complete_scroll_depth is: the
                           tracking context may read no row, and an UPDATE
                           has to find the row before it can change it. It
                           checks the website against the declared context
                           and can only ever turn NULL into true.

Revision ID: f7d2b9e5c36a
Revises: e6c1a8d4b25f
Create Date: 2026-12-02 15:00:00.000000

"""
import sqlalchemy as sa
from alembic import op

from app.migration_grants import grant


revision = 'f7d2b9e5c36a'
down_revision = 'e6c1a8d4b25f'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('pageviews', sa.Column('engaged', sa.Boolean(), nullable=True))

    op.execute(
        """
        CREATE OR REPLACE FUNCTION argus_mark_engaged(
            p_website_id integer,
            p_visitor_hash varchar,
            p_path varchar
        )
        RETURNS boolean
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            WITH allowed AS (
                SELECT p_website_id AS id
                 WHERE current_setting('app.context', true) = 'tracking'
                   AND p_website_id = NULLIF(current_setting('app.website_id', true), '')::integer
            ), target AS (
                SELECT pv.id, pv."timestamp"
                  FROM pageviews pv
                  JOIN allowed a ON a.id = pv.website_id
                 WHERE pv.website_id = p_website_id
                   AND pv.visitor_hash = p_visitor_hash
                   AND pv.path = p_path
                   AND pv."timestamp" > now() - INTERVAL '30 minutes'
                 ORDER BY pv."timestamp" DESC
                 LIMIT 1
            ), updated AS (
                UPDATE pageviews p
                   SET engaged = true
                  FROM target t
                 WHERE p.id = t.id
                   AND p."timestamp" = t."timestamp"
                   AND p.engaged IS NULL
                RETURNING 1
            )
            SELECT EXISTS (SELECT 1 FROM updated)
        $$;
        """
    )

    grant("EXECUTE", "FUNCTION argus_mark_engaged(integer, varchar, varchar)")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS argus_mark_engaged(integer, varchar, varchar)")
    op.drop_column('pageviews', 'engaged')
