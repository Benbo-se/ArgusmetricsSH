"""A token that may send events, and nothing else (#211)

Until now a server could only reach the collection the way a browser does:
unauthenticated, with the visitor taken from the caller's own address and
user agent. So a web server reporting an order was one visitor called
python-requests, and was refused as a bot before it got that far.

The server API takes the visitor's address and user agent in the request
body instead, and that cannot be offered without a credential: anyone could
then write any visitor into any website. The credential is an API token, but
not the one that already exists. That one reads, and it is the token people
paste into an AI assistant. A token that sits in a web server's environment
should not be able to read a year of statistics, and a token in an assistant
should not be able to write.

  api_tokens.scope         'read' for every token there is, which keeps them
                           exactly what they were. 'events' for the new kind.

  argus_resolve_api_token  now answers only for 'read'. An events token shown
                           to the statistics API, the websocket or the MCP
                           server is an unknown token.

  argus_resolve_event_token(hash)
                           the website and tracking code behind an events
                           token, for an active website. SECURITY DEFINER for
                           the reason the other resolvers are: it runs before
                           any context exists. It also stamps last_used_at,
                           which the tracking context the request continues in
                           could not do itself.

Revision ID: a1e4c7f9d02b
Revises: f7d2b9e5c36a
Create Date: 2026-12-02 19:00:00.000000

"""
import sqlalchemy as sa
from alembic import op

from app.migration_grants import grant


revision = 'a1e4c7f9d02b'
down_revision = 'f7d2b9e5c36a'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'api_tokens',
        sa.Column('scope', sa.String(length=16), nullable=False, server_default='read'),
    )
    op.create_check_constraint(
        'ck_api_tokens_scope', 'api_tokens', "scope IN ('read', 'events')"
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION argus_resolve_api_token(token_hash text)
        RETURNS TABLE (website_id integer, owner_email varchar)
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT t.website_id, w.user_email
              FROM api_tokens t
              JOIN websites w ON w.id = t.website_id
             WHERE t.token = token_hash
               AND t.scope = 'read'
        $$;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION argus_resolve_event_token(token_hash text)
        RETURNS TABLE (website_id integer, tracking_code varchar)
        LANGUAGE sql
        VOLATILE
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            WITH used AS (
                UPDATE api_tokens t
                   SET last_used_at = now()
                  FROM websites w
                 WHERE t.token = token_hash
                   AND t.scope = 'events'
                   AND w.id = t.website_id
                   AND w.is_active
                RETURNING t.website_id, w.tracking_code
            )
            SELECT u.website_id, u.tracking_code FROM used u
        $$;
        """
    )

    grant("EXECUTE", "FUNCTION argus_resolve_event_token(text)")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS argus_resolve_event_token(text)")
    op.execute(
        """
        CREATE OR REPLACE FUNCTION argus_resolve_api_token(token_hash text)
        RETURNS TABLE (website_id integer, owner_email varchar)
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT t.website_id, w.user_email
              FROM api_tokens t
              JOIN websites w ON w.id = t.website_id
             WHERE t.token = token_hash
        $$;
        """
    )
    op.drop_constraint('ck_api_tokens_scope', 'api_tokens', type_='check')
    op.drop_column('api_tokens', 'scope')
