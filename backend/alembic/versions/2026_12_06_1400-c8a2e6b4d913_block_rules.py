"""Blocking rules per website (#221)

An owner could not leave out the office, a spam referrer, a country or the
staging host. This is the list of what to leave out, one row per rule.

  block_rules      kind and value, and two columns that say whether the rule
                   has ever done anything: how many requests it has turned
                   away and when the last one was. A rule nobody can see
                   working is a rule nobody trusts.

  argus_resolve_tracking_code(text)
                   returns the website's rules as a seventh field, a JSON
                   array of [id, kind, value]. Recording already asks this
                   function which website a code belongs to, so a website
                   with rules costs no extra round trip and a website without
                   them costs nothing at all. The tracking context still
                   reads no table.

  argus_note_block_hit(integer, integer)
                   counts one request against a rule. SECURITY DEFINER,
                   because the tracking context may not write the table, and
                   it touches the two counters only.

Row-level security follows annotations: everyone on the team reads, owner and
admin write, the tracking context and the public share link have no policy.

An address in a rule is the owner's own entry, typed by them: the office, a
developer's connection. Visitors' addresses are still never stored.

Revision ID: c8a2e6b4d913
Revises: b3f5d8a1e47c
Create Date: 2026-12-06 14:00:00.000000

"""
import sqlalchemy as sa
from alembic import op

from app.migration_grants import grant


revision = 'c8a2e6b4d913'
down_revision = 'b3f5d8a1e47c'
branch_labels = None
depends_on = None


ME = "current_setting('app.user_email', true)"
CTX = "current_setting('app.context', true)"
OWNER = "argus_website_owner(website_id) = " + ME
MEMBER = "argus_member_role(website_id, " + ME + ") IS NOT NULL"
ADMIN = "argus_member_role(website_id, " + ME + ") = 'admin'"

KINDS = "'ip', 'country', 'path', 'referrer', 'hostname'"


def _resolver(with_rules: bool) -> None:
    # The return type changes, so the old signature goes first: Postgres will
    # not replace a function whose OUT parameters differ. Both statements are
    # in the migration's transaction, and a release that selects six columns
    # by name does not mind a seventh.
    op.execute("DROP FUNCTION IF EXISTS argus_resolve_tracking_code(text)")
    rules_column = ",\n            block_rules jsonb" if with_rules else ""
    rules_value = (
        """,
                   COALESCE(
                       (SELECT jsonb_agg(jsonb_build_array(b.id, b.kind, b.value)
                                         ORDER BY b.id)
                          FROM block_rules b
                         WHERE b.website_id = w.id),
                       '[]'::jsonb
                   )"""
        if with_rules else ""
    )
    op.execute(
        f"""
        CREATE FUNCTION argus_resolve_tracking_code(code text)
        RETURNS TABLE (
            id integer,
            domain varchar,
            is_verified boolean,
            is_active boolean,
            owner_email varchar,
            exclude_datacenter boolean{rules_column}
        )
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT w.id, w.domain, w.is_verified, w.is_active, w.user_email,
                   w.exclude_datacenter{rules_value}
              FROM websites w
             WHERE w.tracking_code = code
        $$;
        """
    )
    grant("EXECUTE", "FUNCTION argus_resolve_tracking_code(text)")


def upgrade() -> None:
    op.create_table(
        'block_rules',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('website_id', sa.Integer(),
                  sa.ForeignKey('websites.id', ondelete='CASCADE'), nullable=False),
        sa.Column('kind', sa.String(length=16), nullable=False),
        sa.Column('value', sa.String(length=500), nullable=False),
        sa.Column('hits', sa.BigInteger(), nullable=False, server_default=sa.text('0')),
        sa.Column('last_hit_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True),
                  server_default=sa.text('now()'), nullable=False),
        sa.UniqueConstraint('website_id', 'kind', 'value', name='uq_block_rules_rule'),
        sa.CheckConstraint(f"kind IN ({KINDS})", name='block_rules_kind'),
    )

    op.execute("ALTER TABLE block_rules ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY block_rules_user_read ON block_rules
        FOR SELECT
        USING ({CTX} = 'user' AND ({OWNER} OR {MEMBER}))
        """
    )
    op.execute(
        f"""
        CREATE POLICY block_rules_user_insert ON block_rules
        FOR INSERT
        WITH CHECK ({CTX} = 'user' AND ({OWNER} OR {ADMIN}))
        """
    )
    op.execute(
        f"""
        CREATE POLICY block_rules_user_delete ON block_rules
        FOR DELETE
        USING ({CTX} = 'user' AND ({OWNER} OR {ADMIN}))
        """
    )
    op.execute(
        f"""
        CREATE POLICY block_rules_job_all ON block_rules
        FOR ALL
        USING ({CTX} = 'job')
        WITH CHECK ({CTX} = 'job')
        """
    )

    grant("SELECT, INSERT, UPDATE, DELETE", "TABLE block_rules")
    grant("USAGE, SELECT", "SEQUENCE block_rules_id_seq")

    # Both ids, so the counter of a rule can only be moved by a request that
    # resolved to the rule's own website.
    op.execute(
        """
        CREATE FUNCTION argus_note_block_hit(p_rule integer, p_website integer)
        RETURNS void
        LANGUAGE sql
        VOLATILE
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            UPDATE block_rules
               SET hits = hits + 1, last_hit_at = now()
             WHERE id = p_rule AND website_id = p_website
        $$;
        """
    )
    grant("EXECUTE", "FUNCTION argus_note_block_hit(integer, integer)")

    _resolver(with_rules=True)


def downgrade() -> None:
    _resolver(with_rules=False)
    op.execute("DROP FUNCTION IF EXISTS argus_note_block_hit(integer, integer)")
    op.drop_table('block_rules')
