"""History from Matomo, as pageviews (#53)."""
from datetime import date, datetime, timezone
from urllib.parse import urlsplit

import pytest
from sqlalchemy import text

from app import import_matomo
from app.import_matomo import import_range, pageviews_of, undo

DAY = date(2025, 3, 4)
T0 = int(datetime(2025, 3, 4, 10, 0, tzinfo=timezone.utc).timestamp())

VISIT = {
    "idVisit": 1, "visitorId": "a1b2c3d4e5f60708", "countryCode": "se",
    "deviceType": "Smartphone", "browserName": "Chrome Mobile", "browserVersion": "120.0",
    "operatingSystemName": "Android", "operatingSystemVersion": "14", "languageCode": "sv-se",
    "resolution": "390x844", "referrerUrl": "https://www.google.com/",
    "campaignName": "spring", "campaignSource": "newsletter", "campaignMedium": "email",
    "firstActionTimestamp": T0,
    "actionDetails": [
        {"type": "action", "url": "https://shop.example/pricing?ref=x", "timestamp": T0},
        {"type": "event", "eventCategory": "x", "timestamp": T0 + 5},
        {"type": "action", "url": "https://shop.example/checkout/", "timestamp": T0 + 60},
        {"type": "outlink", "url": "https://elsewhere.example/", "timestamp": T0 + 90},
    ],
}


def _fake(visits_by_day):
    def fetch(matomo_url, token, site_id, day):
        return iter(visits_by_day.get(day, []))
    return fetch


def _rows(db, website):
    return db.execute(
        text("SELECT path, referrer, country, device_type, browser, browser_version, os, os_version,"
             " language, hostname, screen_width, utm_source, utm_campaign, imported_from, visitor_hash"
             " FROM pageviews WHERE website_id = :w ORDER BY timestamp"),
        {"w": website["id"]},
    ).all()


def test_a_visit_becomes_its_pageviews(db, website):
    rows = pageviews_of(VISIT, website["id"], "h")

    assert [r["path"] for r in rows] == ["/pricing", "/checkout/"]
    first, second = rows
    assert first["referrer"] == "https://www.google.com/"
    assert second["referrer"] == "https://shop.example/pricing?ref=x", "the page before, as a browser sends"
    assert (first["country"], first["device_type"], first["browser"], first["browser_version"]) == (
        "SE", "mobile", "Chrome", "120")
    assert (first["os"], first["os_version"], first["screen_width"]) == ("Android", "14", 390)
    assert first["hostname"] == "shop.example" and first["imported_from"] == "matomo"
    assert first["utm_source"] == "newsletter" and first["utm_campaign"] == "spring"


def test_the_visitor_is_a_daily_hash_and_matomos_id_is_gone(db, website):
    one = import_matomo.visitor_hash("https://m.example", 3, VISIT, DAY)
    assert one == import_matomo.visitor_hash("https://m.example", 3, VISIT, DAY)
    assert one != import_matomo.visitor_hash("https://m.example", 3, VISIT, date(2025, 3, 5))
    assert VISIT["visitorId"] not in one


def test_a_range_imports_and_a_second_run_replaces(db, website):
    fetch = _fake({DAY: [VISIT]})
    first = import_range(db, website["id"], "https://m.example", "t", 3, DAY, DAY, fetch=fetch)
    again = import_range(db, website["id"], "https://m.example", "t", 3, DAY, DAY, fetch=fetch)

    assert first == again == {"days": 1, "empty_days": 0, "visits": 1, "pageviews": 2}
    assert len(_rows(db, website)) == 2


def test_imported_rows_count_on_the_dashboard_and_not_against_the_limit(owner_client, db, website):
    def usage():
        return db.execute(text("SELECT coalesce(sum(events), 0) FROM account_usage")).scalar()

    before = usage()
    import_range(db, website["id"], "https://m.example", "t", 3, DAY, DAY, fetch=_fake({DAY: [VISIT]}))

    assert usage() == before
    stats = owner_client.get(
        f"/api/v1/analytics/query/{website['id']}?start_date=2025-03-01&end_date=2025-03-31&dimension=page"
    ).json()
    assert {r["page"] for r in stats["results"]} == {"/pricing", "/checkout/"}


def test_undo_takes_out_only_what_was_imported(db, website):
    db.execute(text("INSERT INTO pageviews (website_id, path, visitor_hash, timestamp) "
                    "VALUES (:w, '/recorded-here', 'v', now())"), {"w": website["id"]})
    db.commit()
    import_range(db, website["id"], "https://m.example", "t", 3, DAY, DAY, fetch=_fake({DAY: [VISIT]}))

    assert undo(db, website["id"]) == 2
    assert [r.path for r in _rows(db, website)] == ["/recorded-here"]


def test_days_without_a_visit_log_are_counted(db, website):
    total = import_range(db, website["id"], "https://m.example", "t", 3,
                         date(2025, 3, 1), date(2025, 3, 3), fetch=_fake({}))

    assert total == {"days": 3, "empty_days": 3, "visits": 0, "pageviews": 0}


def test_a_refusal_stops_with_a_sentence(db, website, monkeypatch, capsys):
    def refuse(*args):
        raise import_matomo.ImportError_("Matomo refused: You can't access this resource")

    monkeypatch.setattr(import_matomo, "fetch_visits", refuse)
    monkeypatch.setenv("MATOMO_TOKEN", "t")
    monkeypatch.setattr(import_matomo, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)

    code = import_matomo.main(["--website", str(website["id"]), "--matomo-url", "https://m.example",
                               "--site-id", "3", "--from", "2025-03-01", "--to", "2025-03-02"])

    assert code == 1
    assert "can't access" in capsys.readouterr().err


def _matomo(monkeypatch, answer):
    """httpx pointed at a fake Matomo; `answer` gets the form and returns
    (status, json)."""
    import httpx
    from urllib.parse import parse_qs

    seen = []

    def handler(request):
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        seen.append((str(request.url), form))
        status, body = answer(form)
        return httpx.Response(status, json=body)

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return seen


def test_the_visit_log_is_read_a_page_at_a_time(monkeypatch):
    monkeypatch.setattr(import_matomo, "PAGE_SIZE", 2)
    log = [dict(VISIT, idVisit=i) for i in range(5)]
    seen = _matomo(monkeypatch, lambda f: (200, log[int(f["filter_offset"]):int(f["filter_offset"]) + 2]))

    visits = list(import_matomo.fetch_visits("https://m.example/", "secret", 3, DAY))

    assert [v["idVisit"] for v in visits] == [0, 1, 2, 3, 4]
    url, form = seen[0]
    assert url == "https://m.example/index.php"
    assert form["method"] == "Live.getLastVisitsDetails" and form["date"] == "2025-03-04"
    assert form["token_auth"] == "secret"
    assert urlsplit(url).query == "", "the token goes in the body, never in the address"


def test_a_refusal_from_matomo_is_a_sentence(monkeypatch):
    _matomo(monkeypatch, lambda f: (200, {"result": "error", "message": "You can't access this resource"}))

    with pytest.raises(import_matomo.ImportError_, match="can't access"):
        list(import_matomo.fetch_visits("https://m.example", "t", 3, DAY))
