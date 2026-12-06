#!/bin/sh
# Container entrypoint: bring the schema to head, then start the app.
#
# Three cases are handled before `alembic upgrade head`:
#   1. Fresh database          -> upgrade creates the full schema (baseline).
#   2. Pre-Alembic database    -> tables exist (created by the old create_all
#      path) but alembic_version doesn't; re-running create_table would fail,
#      so we adopt the schema by stamping the baseline first.
#   3. A schema newer than this image (#189) -> the database is at a revision
#      this image has no migration file for. That is a rollback: the release
#      after this one migrated, failed its health check, and the deploy
#      started this image again. `alembic upgrade head` cannot even locate
#      the revision and would exit, so the rollback would never come up.
#      Migrations here only add, so the older code runs on the newer schema;
#      skip the upgrade, say so loudly, and start.
set -e

# Migrations run as the DB owner; the app itself may run as a least-privilege
# role (DATABASE_URL). MIGRATION_DATABASE_URL falls back to DATABASE_URL for
# the simple single-role setup.
MIG_URL="${MIGRATION_DATABASE_URL:-$DATABASE_URL}"

DATABASE_URL="$MIG_URL" python -m app.migrate_on_start

exec "$@"
