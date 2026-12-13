"""Account tokens (#212): one read token for every website a person can read."""
import uuid

import pytest
from sqlalchemy import text

from app.services import account_tokens
from app.services.token_service import TokenService

STATS = "/api/v1/analytics/stats/{}"


def _token(db, email, expires="NULL"):
    raw = f"argacc_{uuid.uuid4().hex}"
    db.execute(
        text("INSERT INTO account_tokens (user_email, name, token, created_at, expires_at)"
             f" VALUES (:e, 'Grafana', :t, now(), {expires})"),
        {"e": email, "t": TokenService.hash_token(raw)},
    )
    db.commit()
    return raw


def _stranger_site(db):
    email = f"stranger-{uuid.uuid4().hex[:8]}@example.com"
    db.execute(text("INSERT INTO users (email, is_verified, created_at) VALUES (:e, true, now())"), {"e": email})
    site = db.execute(text(
        "INSERT INTO websites (name, domain, user_email, tracking_code, verification_token, is_verified,"
        " is_active, email_reports_enabled, is_public, public_password_enabled, created_at)"
        " VALUES ('Theirs', 'https://theirs.example.com', :e, :tc, 'tok', true, true, false, false, false, now())"
        " RETURNING id"), {"e": email, "tc": uuid.uuid4().hex[:8]}).scalar()
    db.commit()
    return site


def test_one_token_reads_every_website_of_the_account(client, db, website, second_website):
    token = _token(db, website["email"])
    for site in (website, second_website):
        r = client.get(STATS.format(site["id"]), headers={"X-API-Token": token})
        assert r.status_code == 200, r.text[:200]
    used = db.execute(text("SELECT last_used_at FROM account_tokens WHERE token = :t"),
                      {"t": TokenService.hash_token(token)}).scalar()
    assert used is not None


def test_and_nothing_the_account_cannot_read(client, db, website):
    token = _token(db, website["email"])
    r = client.get(STATS.format(_stranger_site(db)), headers={"X-API-Token": token})
    assert r.status_code == 404


@pytest.mark.parametrize("expires, works", [
    ("now() + interval '1 day'", True),
    ("now() - interval '1 minute'", False),
])
def test_it_works_until_it_expires(client, db, website, expires, works):
    token = _token(db, website["email"], expires)
    r = client.get(STATS.format(website["id"]), headers={"X-API-Token": token})
    assert (r.status_code == 200) is works


def test_it_cannot_write(client, db, website):
    token = _token(db, website["email"])
    r = client.post(f"/api/v1/analytics/goals?website_id={website['id']}",
                    json={"name": "Lead", "event_name": "lead"}, headers={"X-API-Token": token})
    assert r.status_code == 401


def test_the_assistant_connection_wants_a_website_token(client, db, website, monkeypatch):
    from app.config import settings
    from app.middleware.rate_limit import rate_limiter

    monkeypatch.setattr(settings, "MCP_ENABLED", True)
    rate_limiter.reset()
    token = _token(db, website["email"])
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    headers={"Authorization": f"Bearer {token}",
                             "Accept": "application/json, text/event-stream"})
    assert r.status_code == 401
    assert "website's read token" in r.text


def test_made_shown_once_listed_and_revoked(owner_client, db, website):
    r = owner_client.post("/dashboard/account/tokens", data={"name": "Grafana", "expires": "90"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    shown = r.text.split('id="new-account-token"', 1)[1].split(">", 1)[1].split("<", 1)[0]
    assert shown.startswith(account_tokens.PREFIX)

    row = db.execute(text("SELECT id, token, expires_at FROM account_tokens WHERE user_email = :e"),
                     {"e": website["email"]}).one()
    assert row.token == TokenService.hash_token(shown)
    assert row.expires_at is not None

    page = owner_client.get("/dashboard/account")
    assert "Grafana" in page.text and shown not in page.text

    r = owner_client.post("/dashboard/account/tokens/revoke", data={"token_id": row.id}, follow_redirects=False)
    assert r.status_code == 303
    assert db.execute(text("SELECT count(*) FROM account_tokens WHERE id = :i"), {"i": row.id}).scalar() == 0


def test_a_token_needs_a_name_and_a_known_expiry(owner_client):
    assert owner_client.post("/dashboard/account/tokens", data={"name": " ", "expires": "90"}).status_code == 400
    assert owner_client.post("/dashboard/account/tokens", data={"name": "x", "expires": "7"}).status_code == 400
    assert owner_client.post("/dashboard/account/tokens", data={"name": "x", "expires": "soon"}).status_code == 400


def test_someone_elses_token_cannot_be_revoked(owner_client, db, website):
    other_site = _stranger_site(db)
    other = db.execute(text("SELECT user_email FROM websites WHERE id = :w"), {"w": other_site}).scalar()
    _token(db, other)
    their_id = db.execute(text("SELECT id FROM account_tokens WHERE user_email = :e"), {"e": other}).scalar()
    owner_client.post("/dashboard/account/tokens/revoke", data={"token_id": their_id})
    assert db.execute(text("SELECT count(*) FROM account_tokens WHERE id = :i"), {"i": their_id}).scalar() == 1
