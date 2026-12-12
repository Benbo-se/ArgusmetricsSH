"""A rule can also leave out what is already stored, and give it back (#221).

Labelled, never deleted: the rows get traffic_class 'rule:<id>', every number
leaves them out, and deleting the rule takes the label off again.
"""
import pytest
from sqlalchemy import text

from app.services.analytics_query_service import AnalyticsQueryService

API = "/api/v1/block-rules"
WINDOW = "start_date=2020-01-01&end_date=2099-01-01"


def _view(db, website, visitor, path="/", **columns):
    names = ", ".join(["website_id", "path", "visitor_hash", "timestamp", *columns])
    marks = ", ".join([":w", ":p", ":v", "now() - interval '1 hour'", *(f":{c}" for c in columns)])
    db.execute(text(f"INSERT INTO pageviews ({names}) VALUES ({marks})"),
               {"w": website["id"], "p": path, "v": visitor, **columns})


def _pageviews(client, website):
    return client.get(f"/api/v1/analytics/query/{website['id']}?{WINDOW}&metrics=pageviews").json()[
        "results"][0]["pageviews"]


def _add(client, website, kind, value, history=True):
    return client.post(f"{API}?website_id={website['id']}",
                       json={"kind": kind, "value": value, "apply_to_history": history})


def _labels(db, website):
    return dict(db.execute(
        text("SELECT path, traffic_class FROM pageviews WHERE website_id = :w"), {"w": website["id"]}
    ).all())


@pytest.fixture
def stored(db, website):
    _view(db, website, "se", "/a", country="SE")
    _view(db, website, "no", "/b", country="NO")
    _view(db, website, "crawler", "/c", country="SE", traffic_class="datacenter")
    db.commit()


def test_a_country_rule_leaves_out_the_stored_rows_and_counts_them(owner_client, db, website, stored):
    assert _pageviews(owner_client, website) == 2

    response = _add(owner_client, website, "country", "SE")

    assert response.status_code == 201, response.text
    rule = response.json()
    assert rule["history_labelled"] == 1, "the crawler's row keeps its own label"
    assert _labels(db, website) == {"/a": f"rule:{rule['id']}", "/b": None, "/c": "datacenter"}
    assert _pageviews(owner_client, website) == 1


def test_deleting_the_rule_gives_them_back(owner_client, db, website, stored):
    rule = _add(owner_client, website, "country", "SE").json()

    response = owner_client.delete(f"{API}/{rule['id']}?website_id={website['id']}")

    assert response.status_code == 200
    db.expire_all()
    assert _labels(db, website)["/a"] is None
    assert _pageviews(owner_client, website) == 2


def test_without_the_box_nothing_earlier_changes(owner_client, db, website, stored):
    rule = _add(owner_client, website, "country", "SE", history=False).json()

    assert rule["history_labelled"] == 0
    assert _labels(db, website)["/a"] is None


def test_an_address_cannot_and_no_rule_is_made(owner_client, db, website, stored):
    response = _add(owner_client, website, "ip", "203.0.113.7")

    assert response.status_code == 400
    assert "never stored" in response.text
    assert owner_client.get(f"{API}?website_id={website['id']}").json() == []


@pytest.mark.parametrize("kind, value, paths, left", [
    ("path", "/blog/*", ["/blog/one?x=1", "/blog/two/", "/blogger"], {"/blog/one?x=1", "/blog/two/"}),
    ("referrer", "spam.example", ["/r1", "/r2", "/r3"], {"/r1", "/r2"}),
    ("hostname", "staging.example.com", ["/h1", "/h2", "/h3"], {"/h1"}),
])
def test_each_kind_matches_stored_rows_as_it_matches_requests(
    owner_client, db, website, kind, value, paths, left
):
    extra = {
        "referrer": [{"referrer": "https://www.spam.example/x"}, {"referrer": "https://a.spam.example/"},
                     {"referrer": "https://notspam.example/"}],
        "hostname": [{"hostname": "staging.example.com"}, {"hostname": "example.com"},
                     {"hostname": "staging.example.com.evil"}],
    }.get(kind, [{}, {}, {}])
    for i, (path, columns) in enumerate(zip(paths, extra)):
        _view(db, website, f"v{i}", path, **columns)
    db.commit()

    rule = _add(owner_client, website, kind, value).json()

    labelled = {p for p, label in _labels(db, website).items() if label == f"rule:{rule['id']}"}
    assert labelled == left


def test_a_rule_label_stays_out_even_where_hosting_traffic_counts(owner_client, db, website, stored):
    db.execute(text("UPDATE websites SET exclude_datacenter = false WHERE id = :w"), {"w": website["id"]})
    db.commit()
    assert _pageviews(owner_client, website) == 3

    _add(owner_client, website, "country", "NO")

    assert _pageviews(owner_client, website) == 2


def test_the_hosting_count_is_only_hosting(db, website, stored):
    from datetime import datetime, timedelta, timezone

    db.execute(text("UPDATE pageviews SET traffic_class = 'rule:1' WHERE path = '/b'"))
    db.commit()
    now = datetime.now(timezone.utc)

    kept_out = AnalyticsQueryService(db).count_kept_out(website["id"], now - timedelta(days=1), now)

    assert kept_out == 1
