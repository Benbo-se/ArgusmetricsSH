"""Bring the schema to head before the app starts. Run by entrypoint.sh.

Three cases, the third of which is why this is a module with a test and not
four lines of shell:

1. A fresh database: ``alembic upgrade head`` creates everything.
2. A database from before Alembic: the tables exist but ``alembic_version``
   does not, so the schema is adopted by stamping it first.
3. A database at a revision this image has no migration file for (#189).
   That is a rollback. The release after this one migrated, failed its health
   check, and the deploy started this image again. ``alembic upgrade head``
   cannot locate the revision and exits, so the container restarts for ever
   and the rollback never comes up. Migrations here only add, so the older
   code runs on the newer schema: skip the upgrade, say so, and start.
"""
import subprocess
import sys
from typing import Iterable, List

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text


def known_revisions(config_path: str = "alembic.ini") -> set:
    """Every revision this image carries a migration file for."""
    script = ScriptDirectory.from_config(Config(config_path))
    return {rev.revision for rev in script.walk_revisions()}


def unknown_revisions(current: Iterable[str], known: Iterable[str]) -> List[str]:
    """The revisions the database is at that this image does not know."""
    known = set(known)
    return [rev for rev in current if rev not in known]


def main(database_url: str) -> int:
    engine = create_engine(database_url)
    try:
        with engine.connect() as conn:
            tables = inspect(conn).get_table_names()
            current = []
            if "alembic_version" in tables:
                current = [
                    row[0]
                    for row in conn.execute(text("SELECT version_num FROM alembic_version"))
                ]
    finally:
        engine.dispose()

    if "users" in tables and "alembic_version" not in tables:
        print("entrypoint: pre-Alembic schema detected -> alembic stamp head", flush=True)
        subprocess.run(["alembic", "stamp", "head"], check=True)

    ahead = unknown_revisions(current, known_revisions())
    if ahead:
        print(
            "entrypoint: WARNING: the database is at revision "
            + ", ".join(ahead)
            + ", which this image has no migration for. The schema is newer"
            " than the code, as after a rollback. Skipping alembic upgrade and"
            " starting on the schema as it is.",
            flush=True,
        )
        return 0

    print("entrypoint: alembic upgrade head", flush=True)
    subprocess.run(["alembic", "upgrade", "head"], check=True)
    return 0


if __name__ == "__main__":
    from app.config import settings

    sys.exit(main(settings.DATABASE_URL))
