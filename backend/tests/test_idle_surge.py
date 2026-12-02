"""A surge of visitors who do nothing is said out loud (#298).

Measured on a real site: 1,194 visitors in a week where the week before had
about sixty, every one of them a single pageview with no scroll and no
referrer, from addresses used once each. The dashboard said visitors were up
1,742 % and, on the line below, that nothing was unusual. Every check looked
at the running hour, and a few visits an hour is not a spike.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.services.anomaly_detection_service import AnomalyDetectionService


def _visits(db, website_id, name, count, hours_ago, *, pages=1, depth=None,
            country="US", label=None):
    """`count` visitors, each with `pages` pageviews, spread over an hour."""
    now = datetime.now(timezone.utc)
    for n in range(count):
        for page in range(pages):
            db.execute(
                text(
                    'INSERT INTO pageviews (website_id, path, visitor_hash, "timestamp", '
                    "scroll_depth, country, traffic_class) "
                    "VALUES (:w, :p, :h, :t, :d, :c, :l)"
                ),
                {
                    "w": website_id, "p": f"/page-{page}", "h": f"{name}-{n}",
                    "t": now - timedelta(hours=hours_ago, seconds=n * 30 + page),
                    "d": depth, "c": country, "l": label,
                },
            )
    db.commit()


def _readers(db, website_id, name, count, hours_ago):
    _visits(db, website_id, name, count, hours_ago, pages=2, depth=60, country="SE")


def test_a_week_of_idle_visitors_is_reported(db, website):
    wid = website["id"]
    _readers(db, wid, "before", 20, hours_ago=24 * 10)
    _visits(db, wid, "flood", 150, hours_ago=24 * 3)
    _visits(db, wid, "flood-sg", 40, hours_ago=24 * 2, country="SG")
    _readers(db, wid, "now", 10, hours_ago=30)

    found = AnomalyDetectionService(db).detect_idle_surge(wid)

    assert found is not None
    assert found["type"] == "idle_surge"
    assert found["period"] == "the last 7 days"
    assert found["visitors"] == 200
    assert found["usual_visitors"] == 20
    assert found["idle_share"] == 0.95
    assert found["countries"] == ["US", "SG", "SE"]
    assert "10 times the 7 days before (20)" in found["message"]
    assert "95% of them opened one page" in found["message"]
    # And it reaches the panel, which asks for everything at once.
    assert found["type"] in [a["type"] for a in AnomalyDetectionService(db).run_all_detections(wid, None)]


def test_it_speaks_on_the_first_day(db, website):
    """Before the week's total has had time to triple."""
    wid = website["id"]
    for day in range(2, 9):
        # Half a day in from the edge, so the seventh day is inside the week.
        _readers(db, wid, f"day-{day}", 10, hours_ago=24 * day - 12)
    _visits(db, wid, "flood", 90, hours_ago=5)

    found = AnomalyDetectionService(db).detect_idle_surge(wid)

    assert found is not None
    assert found["period"] == "the last 24 hours"
    assert found["visitors"] == 90
    assert found["usual_visitors"] == 10
    assert "9 times a usual day (10)" in found["message"]


def test_growth_among_people_who_read_is_not_reported(db, website):
    """Being linked from somewhere looks the same in the total, and is not this."""
    wid = website["id"]
    _readers(db, wid, "before", 20, hours_ago=24 * 10)
    _readers(db, wid, "linked", 150, hours_ago=24 * 3)
    # A third of them bouncing is ordinary.
    _visits(db, wid, "bounced", 50, hours_ago=24 * 3)

    assert AnomalyDetectionService(db).detect_idle_surge(wid) is None


def test_a_site_that_always_looked_like_this_is_not_reported(db, website):
    wid = website["id"]
    _visits(db, wid, "before", 80, hours_ago=24 * 10)
    _visits(db, wid, "now", 100, hours_ago=24 * 3)

    assert AnomalyDetectionService(db).detect_idle_surge(wid) is None


def test_a_handful_is_not_a_pattern(db, website):
    wid = website["id"]
    _visits(db, wid, "few", 30, hours_ago=24 * 3)

    assert AnomalyDetectionService(db).detect_idle_surge(wid) is None


def test_a_new_site_has_no_week_before_to_compare_with(db, website):
    wid = website["id"]
    _visits(db, wid, "flood", 80, hours_ago=24 * 3)

    found = AnomalyDetectionService(db).detect_idle_surge(wid)

    assert found is not None
    assert "up from almost none" in found["message"]


def test_traffic_already_kept_out_is_not_counted_again(db, website):
    """Hosting traffic is left out of the numbers, so it cannot inflate them."""
    wid = website["id"]
    _visits(db, wid, "crawler", 200, hours_ago=24 * 3, label="datacenter")

    assert AnomalyDetectionService(db).detect_idle_surge(wid) is None
