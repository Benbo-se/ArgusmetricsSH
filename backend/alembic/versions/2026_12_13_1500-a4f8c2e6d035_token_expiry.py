"""An API token can expire (#212)

Revision ID: a4f8c2e6d035
Revises: f3e7b1d5c924
Create Date: 2026-12-13 15:00:00.000000

api_tokens.expires_at: after it the token is refused, by both functions that
resolve one (statistics and events) and by the application's own check.
NULL is a token that does not expire, as every token was until now.
"""
from alembic import op
import sqlalchemy as sa

from app.migration_grants import grant

revision = 'a4f8c2e6d035'
down_revision = 'f3e7b1d5c924'
branch_labels = None
depends_on = None


def _functions(alive: str) -> None:
    op.execute(
        f"""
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
               AND t.scope = 'read'{alive}
        $$;
        """
    )
    op.execute(
        f"""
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
                   AND w.is_active{alive}
                RETURNING t.website_id, w.tracking_code
            )
            SELECT u.website_id, u.tracking_code FROM used u
        $$;
        """
    )
    grant("EXECUTE", "FUNCTION argus_resolve_api_token(text)")
    grant("EXECUTE", "FUNCTION argus_resolve_event_token(text)")


def upgrade() -> None:
    op.add_column('api_tokens', sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True))
    _functions("\n               AND (t.expires_at IS NULL OR t.expires_at > now())")


def downgrade() -> None:
    _functions("")
    op.drop_column('api_tokens', 'expires_at')
