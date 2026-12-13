"""Account tokens: one token that reads every website the account can (#212)

Revision ID: e8c4a1f7b259
Revises: d7a2b9e4f368
Create Date: 2026-12-14 11:00:00.000000

  account_tokens  a read token that belongs to a person rather than to a
                  website. It acts as that person, with their roles, on every
                  website they can read, and on nothing else: an agency
                  reading its twelve clients' numbers needs one token, not
                  twelve. It can only read, as a website's read token, and it
                  can expire.

Row-level security: a person sees, creates and revokes only their own, and a
job may do everything. argus_resolve_account_token answers who a token
belongs to before any context exists, as argus_resolve_api_token does for a
website's tokens.
"""
import sqlalchemy as sa
from alembic import op

from app.migration_grants import grant

revision = 'e8c4a1f7b259'
down_revision = 'd7a2b9e4f368'
branch_labels = None
depends_on = None

ME = "current_setting('app.user_email', true)"
CTX = "current_setting('app.context', true)"


def upgrade() -> None:
    op.create_table(
        'account_tokens',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('user_email', sa.String(length=255),
                  sa.ForeignKey('users.email', ondelete='CASCADE', onupdate='CASCADE'),
                  nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('token', sa.String(length=128), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index('ix_account_tokens_token', 'account_tokens', ['token'], unique=True)
    op.create_index('ix_account_tokens_user_email', 'account_tokens', ['user_email'])

    op.execute("ALTER TABLE account_tokens ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY account_tokens_user_own ON account_tokens
        FOR ALL
        USING ({CTX} = 'user' AND user_email = {ME})
        WITH CHECK ({CTX} = 'user' AND user_email = {ME})
        """
    )
    op.execute(
        f"""
        CREATE POLICY account_tokens_job_all ON account_tokens
        FOR ALL
        USING ({CTX} = 'job')
        WITH CHECK ({CTX} = 'job')
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION argus_resolve_account_token(token_hash text)
        RETURNS varchar
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT t.user_email
              FROM account_tokens t
             WHERE t.token = token_hash
               AND (t.expires_at IS NULL OR t.expires_at > now())
        $$;
        """
    )
    grant("SELECT, INSERT, UPDATE, DELETE", "TABLE account_tokens")
    grant("USAGE, SELECT", "SEQUENCE account_tokens_id_seq")
    grant("EXECUTE", "FUNCTION argus_resolve_account_token(text)")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS argus_resolve_account_token(text)")
    op.drop_table('account_tokens')
