"""The query API: metrics, one dimension, the dashboard's filters (#212)."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from tests.test_auth_context import _make_api_token

WINDOW = "start_date=2020-01-01&end_date=2099-01-01"


def _view(db, website, visitor, minutes_ago, path="/", **columns):
    names = ", ".join(["website_id", "path", "visitor_hash", "timestamp", *columns])
    marks = ", ".join([":w", ":p", ":v", "now() - make_interval(mins => :m)", *(f":{c}" for c in columns)])
    db.execute(text(f"INSERT INTO pageviews ({names}) VALUES ({marks})"),
               {"w": website["id"], "p": path, "v": visitor, "m": minutes_ago, **columns})


def _ask(client, website, query="", headers=None):
    response = client.get(f"/api/v1/analytics/query/{website['id']}?{WINDOW}&{query}", headers=headers)
    return response


@pytest.fixture
def traffic(db, website):
    # alice: two pages in one visit, from Sweden via a newsletter
    _view(db, website, "alice", 50, "/", country="SE", referrer="https://news.example/")
    _view(db, website, "alice", 45, "/pricing", country="SE")
    # bob: one page, a bounce, from Norway
    _view(db, website, "bob", 40, "/blog/post", country="NO", referrer="https://search.example/")
    # carol: one page, Sweden
    _view(db, website, "carol", 30, "/blog/other", country="SE")
    db.commit()


def test_the_totals_by_default(owner_client, website, traffic):
    data = _ask(owner_client, website).json()

    assert data["metrics"] == ["visitors", "pageviews"]
    assert data["results"] == [{"visitors": 3, "pageviews": 4}]


def test_cut_by_a_dimension_largest_first(owner_client, website, traffic):
    data = _ask(owner_client, website, "dimension=country").json()

    assert data["results"] == [
        {"country": "SE", "visitors": 2, "pageviews": 3},
        {"country": "NO", "visitors": 1, "pageviews": 1},
    ]


def test_the_dashboards_filters_apply(owner_client, website, traffic):
    data = _ask(owner_client, website, "dimension=page&page__contains=/blog").json()

    assert {r["page"] for r in data["results"]} == {"/blog/post", "/blog/other"}
    assert data["filters"] == [{"dimension": "page", "operator": "contains", "value": "/blog"}]


def test_visits_are_the_dashboards_visits(owner_client, website, traffic):
    data = _ask(owner_client, website, "metrics=visits,bounce_rate,views_per_visit,visit_duration").json()

    assert data["results"] == [{
        "visits": 3, "bounce_rate": 66.7, "views_per_visit": 1.33, "visit_duration": 100,
    }]


def test_a_visit_belongs_to_its_first_pageview(owner_client, website, traffic):
    data = _ask(owner_client, website, "metrics=visits,bounce_rate&dimension=referrer").json()

    by_referrer = {r["referrer"]: r for r in data["results"]}
    assert by_referrer["https://news.example/"] == {
        "referrer": "https://news.example/", "visits": 1, "bounce_rate": 0.0,
    }
    assert by_referrer["https://search.example/"]["bounce_rate"] == 100.0
    assert by_referrer[None]["visits"] == 1


def test_days_come_in_time_order(owner_client, db, website):
    _view(db, website, "a", 60 * 24 * 2)
    _view(db, website, "b", 60 * 24 * 2)
    _view(db, website, "c", 5)
    db.commit()

    data = _ask(owner_client, website, "dimension=date").json()

    assert [r["visitors"] for r in data["results"]] == [2, 1]
    assert data["results"][0]["date"] < data["results"][1]["date"]


def test_a_page_of_rows_and_how_many_there_are(owner_client, website, traffic):
    data = _ask(owner_client, website, "dimension=page&limit=2&offset=1&order=page:asc").json()

    assert data["total_rows"] == 4
    assert [r["page"] for r in data["results"]] == ["/blog/other", "/blog/post"]


def test_hosting_traffic_is_left_out(owner_client, db, website):
    _view(db, website, "crawler", 5, traffic_class="datacenter")
    _view(db, website, "person", 5)
    db.commit()

    assert _ask(owner_client, website).json()["results"] == [{"visitors": 1, "pageviews": 1}]


@pytest.mark.parametrize("query, says", [
    ("metrics=sessions", "Unknown metric 'sessions'"),
    ("dimension=city", "Unknown dimension 'city'"),
    ("metrics=visitors&order=pageviews", "Sort by a metric that was asked for"),
    ("order=visitors:up", "name:asc or name:desc"),
])
def test_a_question_it_cannot_answer_is_refused_in_words(owner_client, website, query, says):
    response = _ask(owner_client, website, query)

    assert response.status_code == 400
    assert says in response.text


def test_a_read_token_reaches_its_own_website_only(client, db, website, traffic):
    token = _make_api_token(db, website["id"])
    other = db.execute(
        text("INSERT INTO websites (name, domain, user_email, tracking_code, verification_token, "
             "is_verified, is_active, email_reports_enabled, is_public, public_password_enabled, created_at) "
             "VALUES ('Other', 'https://other-query.example', :e, 'oq123456', 'tok-oq', true, true, "
             "false, false, false, now()) RETURNING id"),
        {"e": website["email"]},
    ).scalar()
    db.commit()

    mine = _ask(client, website, headers={"X-API-Token": token})
    theirs = client.get(f"/api/v1/analytics/query/{other}?{WINDOW}",
                        headers={"X-API-Token": token})

    assert mine.status_code == 200 and mine.json()["results"] == [{"visitors": 3, "pageviews": 4}]
    assert theirs.status_code == 404


def test_a_row_per_source(owner_client, db, website):
    _view(db, website, "a", 5, referrer="https://www.google.com/")
    _view(db, website, "b", 5, referrer="https://www.google.se/")
    _view(db, website, "c", 5, referrer="https://news.example/x")
    db.commit()

    data = _ask(owner_client, website, "dimension=source").json()

    assert data["results"][0] == {"source": "google", "visitors": 2, "pageviews": 2}
