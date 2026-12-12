"""An API token can expire, and then it is no token (#212)."""
import uuid

import pytest
from sqlalchemy import text

from app.services.token_service import TokenService
from tests.test_server_events import send

STATS = "/api/v1/analytics/stats/{}"


def _token(db, website_id, scope, expires):
    raw = f"t-{uuid.uuid4().hex}"
    db.execute(
        text("INSERT INTO api_tokens (website_id, name, token, scope, created_at, expires_at) "
             f"VALUES (:w, 'x', :t, :s, now(), {expires})"),
        {"w": website_id, "t": TokenService.hash_token(raw), "s": scope},
    )
    db.commit()
    return raw


@pytest.mark.parametrize("expires, works", [
    ("NULL", True),
    ("now() + interval '1 day'", True),
    ("now() - interval '1 minute'", False),
])
def test_a_read_token_works_until_it_expires(client, db, website, expires, works):
    token = _token(db, website["id"], "read", expires)

    response = client.get(STATS.format(website["id"]), headers={"X-API-Token": token})

    assert (response.status_code == 200) is works, response.text[:200]


def test_an_expired_token_does_not_reach_mcp_either(db, website):
    from app.services.website_lookup import resolve_api_token

    token = _token(db, website["id"], "read", "now() - interval '1 minute'")

    assert resolve_api_token(db, TokenService.hash_token(token)) is None


@pytest.mark.parametrize("expires, works", [
    ("now() + interval '1 day'", True),
    ("now() - interval '1 minute'", False),
])
def test_an_events_token_works_until_it_expires(client, db, website, expires, works):
    token = _token(db, website["id"], "events", expires)

    response = send(client, token, {"type": "event", "name": "signup"})

    assert (response.status_code == 200) is works, response.text[:200]


def test_made_with_an_expiry_and_listed_with_it(owner_client, website):
    made = owner_client.post(f"/api/v1/analytics/tokens?website_id={website['id']}",
                             json={"name": "Grafana", "scope": "read", "expires_in_days": 30})

    assert made.status_code == 201, made.text
    assert made.json()["expires_at"] is not None
    listed = owner_client.get(f"/api/v1/analytics/tokens/{website['id']}").json()
    assert listed[0]["expires_at"] == made.json()["expires_at"]


@pytest.mark.parametrize("days", [0, 4000])
def test_an_expiry_out_of_range_is_refused(owner_client, website, days):
    response = owner_client.post(f"/api/v1/analytics/tokens?website_id={website['id']}",
                                 json={"name": "x", "expires_in_days": days})
    assert response.status_code == 422
