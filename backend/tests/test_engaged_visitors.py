"""Whether anyone did anything, from the tracker's report to the tile (#298).

A pageview says a page was opened. On one site 1,182 of a week's 1,196
visitors opened one page and touched nothing, and the dashboard's largest
number counted every one of them as a visitor. The tracker now reports the
first key, pointer or touch on a pageview, the row keeps that as one bit, and
the visitors tile says how many of its visitors did anything.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.services.analytics_service import AnalyticsService
from app.services.anomaly_detection_service import AnomalyDetectionService

PERSON = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36"
CRAWLER = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"


def _pageview(client, website, path="/read", agent=PERSON):
    response = client.post(
        "/api/v1/analytics/track",
        json={"tracking_code": website["tracking_code"], "path": path},
        headers={"User-Agent": agent},
    )
    assert response.status_code == 200, response.text[:200]


def _touch(client, website, path="/read", agent=PERSON, **headers):
    return client.post(
        "/api/v1/analytics/track-engaged",
        json={"tracking_code": website["tracking_code"], "path": path},
        headers={"User-Agent": agent, **headers},
    )


def _stored(db, website, path="/read"):
    return db.execute(
        text("SELECT engaged FROM pageviews WHERE website_id = :w AND path = :p"),
        {"w": website["id"], "p": path},
    ).scalars().all()


class TestTheReportReachesTheRow:
    def test_a_pageview_starts_unknown(self, client, website, db):
        _pageview(client, website)
        assert _stored(db, website) == [None]

    def test_the_report_marks_it(self, client, website, db):
        _pageview(client, website)

        response = _touch(client, website)

        assert response.status_code == 200
        assert _stored(db, website) == [True]

    def test_only_the_page_it_was_about(self, client, website, db):
        _pageview(client, website, "/read")
        _pageview(client, website, "/other")

        _touch(client, website, "/read")

        assert _stored(db, website, "/read") == [True]
        assert _stored(db, website, "/other") == [None]

    def test_only_the_visitor_it_came_from(self, client, website, db):
        """The row is found from the request, so another browser finds none."""
        _pageview(client, website)

        response = _touch(client, website, agent=PERSON.replace("141.0", "140.0"))

        assert response.status_code == 200
        assert _stored(db, website) == [None]

    def test_it_costs_nothing_against_the_monthly_limit(self, client, website, db):
        usage = text(
            "SELECT events FROM account_usage WHERE owner_email = :e "
            "   AND period_start = date_trunc('month', now())::date"
        )
        _pageview(client, website)
        before = db.execute(usage, {"e": website["email"]}).scalar()

        _touch(client, website)

        assert db.execute(usage, {"e": website["email"]}).scalar() == before


class TestItRefusesWhatAPageviewRefuses:
    def test_an_unknown_tracking_code(self, client):
        response = client.post(
            "/api/v1/analytics/track-engaged",
            json={"tracking_code": "nope", "path": "/x"},
        )
        assert response.status_code == 400

    def test_do_not_track(self, client, website, db):
        _pageview(client, website)

        response = _touch(client, website, DNT="1")

        assert response.json()["message"] == "Tracking skipped (DNT)"
        assert _stored(db, website) == [None]

    def test_a_crawler(self, client, website, db):
        _pageview(client, website)

        response = _touch(client, website, agent=CRAWLER)

        assert response.json()["message"] == "Tracking skipped (Bot)"
        assert _stored(db, website) == [None]

    def test_a_page_nobody_opened_is_not_an_error(self, client, website):
        assert _touch(client, website, "/never-opened").status_code == 200


def _rows(db, website_id, name, count, *, engaged=None, depth=None, days_ago=1):
    when = datetime.now(timezone.utc) - timedelta(days=days_ago)
    for n in range(count):
        db.execute(
            text(
                'INSERT INTO pageviews (website_id, path, visitor_hash, "timestamp", '
                "engaged, scroll_depth) VALUES (:w, '/', :h, :t, :e, :d)"
            ),
            {"w": website_id, "h": f"{name}-{n}", "t": when - timedelta(seconds=n),
             "e": engaged, "d": depth},
        )
    db.commit()


def _stats(db, website_id):
    now = datetime.now(timezone.utc)
    return AnalyticsService(db).get_dashboard_stats(
        website_id=website_id, start_date=now - timedelta(days=7), end_date=now,
    )


class TestTheNumberBesideTheVisitors:
    def test_it_counts_those_who_touched_or_scrolled(self, db, website):
        wid = website["id"]
        _rows(db, wid, "touched", 3, engaged=True)
        _rows(db, wid, "scrolled", 2, depth=40)
        _rows(db, wid, "both", 1, engaged=True, depth=80)
        _rows(db, wid, "nothing", 14)

        stats = _stats(db, wid)

        assert stats["unique_visitors"] == 20
        assert stats["engaged_visitors"] == 6
        assert stats["engagement_reported"] is True

    def test_a_visitor_is_counted_once_however_many_pages(self, db, website):
        wid = website["id"]
        for path in ("/a", "/b", "/c"):
            db.execute(
                text('INSERT INTO pageviews (website_id, path, visitor_hash, "timestamp", engaged) '
                     "VALUES (:w, :p, 'reader', now() - interval '1 hour', true)"),
                {"w": wid, "p": path},
            )
        db.commit()

        assert _stats(db, wid)["engaged_visitors"] == 1

    def test_a_period_before_the_report_existed_says_so(self, db, website):
        """Scrolling is then all there is, and the page must not call it more."""
        wid = website["id"]
        _rows(db, wid, "scrolled", 4, depth=50)
        _rows(db, wid, "nothing", 6)

        stats = _stats(db, wid)

        assert stats["engaged_visitors"] == 4
        assert stats["engagement_reported"] is False

    def test_the_tile_says_it(self, db, website, owner_client):
        wid = website["id"]
        _rows(db, wid, "touched", 3, engaged=True)
        _rows(db, wid, "nothing", 1250)

        tiles = owner_client.get(f"/dashboard/website/{wid}/stats-basic?range=7d").text

        assert "1,253" in tiles
        assert "<strong>3</strong> engaged" in tiles
        assert "scrolled</p>" not in tiles
        assert "is-warning" in tiles, "3 of 1,253 contradicts the number above it"

    def test_the_tile_calls_scrolling_scrolling(self, db, website, owner_client):
        wid = website["id"]
        _rows(db, wid, "scrolled", 4, depth=50)
        _rows(db, wid, "nothing", 6)

        tiles = owner_client.get(f"/dashboard/website/{wid}/stats-basic?range=7d").text

        assert "<strong>4</strong> scrolled" in tiles
        assert "engaged</p>" not in tiles
        assert "is-warning" not in tiles, "not scrolling is not a sign of anything"

    def test_an_empty_period_has_nothing_to_qualify(self, db, website, owner_client):
        tiles = owner_client.get(f"/dashboard/website/{website['id']}/stats-basic?range=7d").text

        assert "stat-note" not in tiles


def test_a_surge_of_people_who_touch_the_page_is_not_automated(db, website):
    """A short page nobody needs to scroll, linked from somewhere busy: one
    pageview each and no depth, which is all the surge check had to go on."""
    wid = website["id"]
    _rows(db, wid, "before", 10, depth=50, days_ago=10)
    _rows(db, wid, "readers", 120, engaged=True, days_ago=2)

    assert AnomalyDetectionService(db).detect_idle_surge(wid) is None


class TestShowingOnlyThem:
    """The line under the visitors is also the way to the people behind it."""

    def test_the_filter_keeps_those_who_did_something(self, db, website):
        from app.services.filters import FilterSet

        wid = website["id"]
        _rows(db, wid, "touched", 3, engaged=True)
        _rows(db, wid, "scrolled", 2, depth=40)
        _rows(db, wid, "nothing", 14)
        now = datetime.now(timezone.utc)
        service = AnalyticsService(db)

        def visitors(**filters):
            return service.get_dashboard_stats(
                website_id=wid, start_date=now - timedelta(days=7), end_date=now,
                filters=FilterSet.of(**filters),
            )["unique_visitors"]

        assert visitors(engagement="engaged") == 5
        assert visitors(engagement__not="engaged") == 14
        assert visitors(engagement="anything else") == 0, (
            "a mistyped value showed the whole site as if it were filtered"
        )

    def test_the_line_is_a_button_that_applies_it(self, db, website, owner_client):
        wid = website["id"]
        _rows(db, wid, "touched", 3, engaged=True)
        _rows(db, wid, "nothing", 7)

        tiles = owner_client.get(f"/dashboard/website/{wid}/stats-basic?range=7d").text

        assert 'data-filter="engagement" data-value="engaged"' in tiles

    def test_filtered_on_it_the_line_has_nothing_to_add(self, db, website, owner_client):
        wid = website["id"]
        _rows(db, wid, "touched", 3, engaged=True)
        _rows(db, wid, "nothing", 7)

        tiles = owner_client.get(
            f"/dashboard/website/{wid}/stats-basic?range=7d&engagement=engaged"
        ).text

        assert ">3<" in tiles.replace(" ", "").replace("\n", "")
        assert "stat-note" not in tiles

    def test_the_page_shows_it_as_a_filter_that_can_be_removed(self, db, website, owner_client):
        wid = website["id"]
        _rows(db, wid, "touched", 3, engaged=True)

        page = owner_client.get(f"/dashboard/website/{wid}?range=7d&engagement=engaged").text

        assert 'data-filter="engagement"' in page
        assert "Engagement" in page

    def test_the_shared_page_shows_the_line_and_cannot_filter(self, db, client, shared_website):
        wid = shared_website["id"]
        _rows(db, wid, "touched", 3, engaged=True)
        _rows(db, wid, "nothing", 7)

        page = client.get(f"/public/{shared_website['share_token']}").text

        assert "<strong>3</strong> engaged" in page
        assert "data-filter=" not in page
