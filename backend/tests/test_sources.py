"""The Sources card lists a row per source, and a source a level down (#169).

google.se and google.com were two rows, and so were two pages of one site.
"""
import json

import pytest
from sqlalchemy import literal, select, text

from app.services.traffic_sources import source_of, source_sql

CASES = [
    ("https://www.google.com/", "google"),
    ("https://www.google.se/search?q=x", "google"),
    ("https://google.co.uk/", "google"),
    ("https://news.google.com/articles/1", "google"),
    ("https://search.yahoo.co.jp/", "yahoo"),
    ("https://yandex.ru/", "yandex"),
    ("https://www.reddit.com/r/coffee", "reddit.com"),
    ("https://old.reddit.com/r/tea/", "old.reddit.com"),
    ("http://WWW.Example.org:8080/x", "example.org"),
    ("example.net/path", "example.net"),
    ("https://t.co/abc", "t.co"),
    ("https://googleblog.example/", "googleblog.example"),
    ("about://newtab", None),
    ("android-app://com.google.android.gm/", None),
    ("", None),
]


@pytest.mark.parametrize("referrer, source", CASES)
def test_a_referrer_has_one_source(referrer, source):
    assert source_of(referrer) == source


def test_the_sql_says_the_same_as_the_python(db):
    for referrer, source in CASES:
        found = db.execute(select(source_sql(literal(referrer)))).scalar()
        assert found == source, referrer


def _view(db, website, visitor, referrer):
    db.execute(
        text("INSERT INTO pageviews (website_id, path, visitor_hash, timestamp, referrer) "
             "VALUES (:w, '/', :v, now() - interval '1 hour', :r)"),
        {"w": website["id"], "v": visitor, "r": referrer},
    )


@pytest.fixture
def sourced(db, website):
    own = db.execute(text("SELECT domain FROM websites WHERE id = :w"), {"w": website["id"]}).scalar()
    _view(db, website, "a", "https://www.google.com/")
    _view(db, website, "b", "https://www.google.se/")
    _view(db, website, "c", "https://www.reddit.com/r/coffee")
    _view(db, website, "d", "https://www.reddit.com/r/tea")
    _view(db, website, "e", "https://kaffebloggen.example/basta/")
    _view(db, website, "f", f"{own}/pricing")
    db.commit()


def test_the_card_has_a_row_per_source(owner_client, website, sourced):
    stats = owner_client.get(f"/api/v1/analytics/stats/{website['id']}").json()

    assert {(r["source"], r["views"]) for r in stats["top_sources"]} == {
        ("google", 2), ("reddit.com", 2), ("kaffebloggen.example", 1),
    }, "the site's own pages are not a source"
    assert len(stats["top_referrers"]) == 5, "the addresses are still there for the API"


def test_one_source_shows_its_own_addresses(owner_client, website, sourced):
    stats = owner_client.get(f"/api/v1/analytics/stats/{website['id']}?source=reddit.com").json()

    assert sorted(r["referrer"] for r in stats["top_referrers"]) == [
        "https://www.reddit.com/r/coffee", "https://www.reddit.com/r/tea",
    ]
    assert stats["total_pageviews"] == 2


def test_the_dashboard_lists_sources_and_then_addresses(owner_client, website, sourced):
    island = 'id="top-referrers-data">'
    page = owner_client.get(f"/dashboard/website/{website['id']}?range=7d").text
    assert page.split(island, 1)[1].startswith('[{"source": ')

    drilled = owner_client.get(f"/dashboard/website/{website['id']}?range=7d&source=google").text
    rows = json.loads(drilled.split(island, 1)[1].split("</script>", 1)[0])
    assert sorted(r["referrer"] for r in rows) == ["https://www.google.com/", "https://www.google.se/"]


def test_the_report_mail_lists_sources(db, website, sourced):
    from app.services.email_reports_service import EmailReportsService

    data = EmailReportsService(db).generate_report_data(website["id"], "weekly")

    assert {(r["referrer"], r["views"]) for r in data["top_referrers"]} >= {("google", 2), ("reddit.com", 2)}
    assert EmailReportsService._source_name("google") == "Google"
