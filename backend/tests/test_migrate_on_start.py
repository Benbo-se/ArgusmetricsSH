"""The entrypoint must come up on a schema newer than the image (#189).

A rollback starts the previous image against a database the failed release
already migrated. Before this, `alembic upgrade head` exited because it could
not locate the revision, so the rollback restarted for ever.
"""
from app import migrate_on_start
from app.config import settings


def _database_revisions(db):
    from sqlalchemy import text

    return [r[0] for r in db.execute(text("SELECT version_num FROM alembic_version"))]


def test_this_image_knows_the_revision_the_database_is_at(db):
    current = _database_revisions(db)
    assert current, "the test database should be migrated"
    assert migrate_on_start.unknown_revisions(current, migrate_on_start.known_revisions()) == []


def test_a_revision_from_a_later_release_is_reported():
    known = migrate_on_start.known_revisions()
    assert migrate_on_start.unknown_revisions(["0f0f0f0f0f0f"], known) == ["0f0f0f0f0f0f"]


def test_a_newer_schema_skips_the_upgrade_and_still_starts(monkeypatch, capsys):
    ran = []
    monkeypatch.setattr(migrate_on_start, "known_revisions", lambda: {"an-older-head"})
    monkeypatch.setattr(migrate_on_start.subprocess, "run", lambda *a, **k: ran.append(a))

    assert migrate_on_start.main(settings.DATABASE_URL) == 0
    assert ran == [], "alembic must not be run against a schema it cannot place"
    assert "newer than the code" in capsys.readouterr().out


def test_a_schema_the_image_knows_is_upgraded(monkeypatch):
    ran = []
    monkeypatch.setattr(migrate_on_start.subprocess, "run", lambda *a, **k: ran.append(a[0]))

    assert migrate_on_start.main(settings.DATABASE_URL) == 0
    assert ran == [["alembic", "upgrade", "head"]]
