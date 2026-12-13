"""The published API description (#212): /api/openapi.json without DEBUG,
holding what a program can call with a token and nothing of the dashboard."""
import pytest

from app.config import settings
from app.main import public_openapi


def test_it_holds_the_token_api_and_the_tracking_endpoints():
    paths = public_openapi()["paths"]
    for path in ("/api/v1/analytics/query/{website_id}", "/api/v1/analytics/stats/{website_id}",
                 "/api/v1/analytics/events", "/api/v1/analytics/track"):
        assert path in paths, path


def test_it_leaves_the_dashboard_and_sign_in_out():
    paths = public_openapi()["paths"]
    for path in paths:
        assert not path.startswith(("/dashboard", "/api/v1/auth", "/public", "/api/v1/websites")), path
    assert "/api/v1/analytics/tokens" not in paths
    assert "/api/v1/analytics/goals" not in paths  # creating a goal needs a session


def test_every_schema_it_names_is_in_it_and_no_other():
    import json

    schema = public_openapi()
    text_ = json.dumps(schema["paths"])
    defined = schema["components"]["schemas"]
    for name in defined:
        # Used by a path, or by another schema that is.
        assert f"#/components/schemas/{name}\"" in text_ or \
            f"#/components/schemas/{name}\"" in json.dumps(defined), name
    assert "AnnotationWrite" not in defined


@pytest.mark.skipif(settings.DEBUG, reason="with DEBUG the full description is served instead")
def test_it_is_served_without_debug(client):
    r = client.get("/api/openapi.json")
    assert r.status_code == 200
    assert r.json()["paths"] == public_openapi()["paths"]
    assert client.get("/api/docs").status_code == 404
