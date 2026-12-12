"""Page speed from the optional vitals script (#228)."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.services import web_vitals

BROWSER = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36"
URL = "/api/v1/analytics/track-vitals"


def _send(client, website, **body):
    return client.post(URL, json={"tracking_code": website["tracking_code"], **body},
                       headers={"User-Agent": BROWSER})


def _rows(db, website):
    return db.execute(
        text("SELECT path, device_type, lcp_ms, inp_ms, cls, ttfb_ms FROM web_vitals WHERE website_id = :w"),
        {"w": website["id"]},
    ).all()


def test_a_page_load_is_stored_with_nothing_about_the_visitor(client, db, website):
    response = _send(client, website, path="/pricing/?x=1", screen_width=390,
                     lcp=2140.4, inp=88, cls=0.0312, ttfb=310)

    assert response.status_code == 200, response.text
    [row] = _rows(db, website)
    assert (row.path, row.device_type, row.lcp_ms, row.inp_ms, float(row.cls), row.ttfb_ms) == (
        "/pricing", "mobile", 2140, 88, 0.0312, 310)
    columns = {c for (c,) in db.execute(text(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'web_vitals'"))}
    assert not columns & {"visitor_hash", "ip", "user_agent", "session_id", "owner_email"}


def test_a_value_out_of_range_is_dropped_and_the_rest_kept(client, db, website):
    _send(client, website, path="/", lcp=999999, inp=-5, cls=0.2)

    [row] = _rows(db, website)
    assert (row.lcp_ms, row.inp_ms, float(row.cls)) == (None, None, 0.2)


def test_nothing_to_store_stores_nothing(client, db, website):
    assert _send(client, website, path="/").json()["message"] == "Nothing to record"
    assert _rows(db, website) == []


def test_refused_like_a_pageview(client, db, website):
    assert client.post(URL, json={"tracking_code": "nosuchxx", "lcp": 100},
                       headers={"User-Agent": BROWSER}).status_code == 404
    client.post(URL, json={"tracking_code": website["tracking_code"], "lcp": 100},
                headers={"User-Agent": "Googlebot/2.1 (+http://www.google.com/bot.html)"})
    client.post(URL, json={"tracking_code": website["tracking_code"], "lcp": 100},
                headers={"User-Agent": BROWSER, "DNT": "1"})

    assert _rows(db, website) == []


def test_a_page_rule_of_the_website_applies(client, db, website):
    db.execute(text("INSERT INTO block_rules (website_id, kind, value) VALUES (:w, 'path', '/admin/*')"),
               {"w": website["id"]})
    db.commit()

    _send(client, website, path="/admin/users", lcp=100)
    _send(client, website, path="/", lcp=100)

    assert [r.path for r in _rows(db, website)] == ["/"]


def _load(db, website, path, lcp, inp=None, cls=None, device="desktop"):
    db.execute(
        text("INSERT INTO web_vitals (website_id, path, device_type, lcp_ms, inp_ms, cls) "
             "VALUES (:w, :p, :d, :l, :i, :c)"),
        {"w": website["id"], "p": path, "d": device, "l": lcp, "i": inp, "c": cls},
    )


def test_the_summary_is_the_75th_percentile_rated(db, website):
    for lcp in (1000, 2000, 3000, 5000):
        _load(db, website, "/", lcp, inp=150, cls=0.3)
    _load(db, website, "/blog", 900)
    db.commit()
    now = datetime.now(timezone.utc)

    s = web_vitals.summary(db, website["id"], now - timedelta(days=1), now + timedelta(minutes=1))

    assert s["loads"] == 5
    assert s["lcp"] == 3000 and s["lcp_rating"] == "needs-work"
    assert s["inp_rating"] == "good" and s["cls_rating"] == "poor"
    assert s["ttfb"] is None and s["ttfb_rating"] is None
    assert [p["path"] for p in s["pages"]] == ["/", "/blog"]


def test_nothing_reported_is_none(db, website):
    now = datetime.now(timezone.utc)
    assert web_vitals.summary(db, website["id"], now - timedelta(days=1), now) is None


def test_the_dashboard_shows_the_card_only_when_there_is_something(owner_client, db, website):
    page = f"/dashboard/website/{website['id']}?range=7d"
    assert "data-vitals" not in owner_client.get(page).text

    _load(db, website, "/", 1800, inp=120, cls=0.05)
    _load(db, website, "/", 1900, inp=120, cls=0.05, device="mobile")
    db.commit()
    html = owner_client.get(page).text

    assert "data-vitals" in html and "Page speed" in html
    assert 'data-vital="lcp"' in html and "Good" in html
    mobile = owner_client.get(page + "&device=mobile").text
    assert "75th percentile of 1 page loads" in mobile
