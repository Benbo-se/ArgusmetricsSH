"""The live card draws pageviews per minute over the last half hour (#206).

What the bars are built from, and that the card says it in numbers, not only
in a picture.
"""
from sqlalchemy import text

from app.routers.dashboard import live_minutes
from app.services.analytics_query_service import AnalyticsQueryService


def _views(db, website, count, minutes_ago, **columns):
    extra = "".join(f", {c}" for c in columns)
    marks = "".join(f", :{c}" for c in columns)
    db.execute(
        text(
            f"INSERT INTO pageviews (website_id, path, visitor_hash, timestamp{extra}) "
            f"SELECT :w, '/', md5(random()::text || g::text), "
            f"       date_trunc('minute', now()) - make_interval(mins => :m) + interval '5 seconds'{marks} "
            f"  FROM generate_series(1, :n) g"
        ),
        {"w": website["id"], "n": count, "m": minutes_ago, **columns},
    )
    db.commit()


def test_each_minute_counts_its_own_and_the_half_hour_ends_now(db, website):
    _views(db, website, 1, 0)
    _views(db, website, 3, 2)
    _views(db, website, 2, 29)
    _views(db, website, 9, 31)  # before the half hour

    minutes = AnalyticsQueryService(db).get_realtime_stats(website["id"])["per_minute"]

    assert len(minutes) == 30
    assert minutes[-1] == 1
    assert minutes[-3] == 3
    assert minutes[0] == 2
    assert sum(minutes) == 6


def test_hosting_traffic_is_left_out(db, website):
    _views(db, website, 4, 1, traffic_class="datacenter")

    minutes = AnalyticsQueryService(db).get_realtime_stats(website["id"])["per_minute"]

    assert sum(minutes) == 0


def test_the_bars_are_scaled_to_the_busiest_minute():
    drawn = live_minutes([0, 2, 4])

    assert drawn["total"] == 6
    tallest = max(drawn["bars"], key=lambda b: b["height"])
    assert tallest["count"] == 4 and tallest["height"] == 46
    assert drawn["bars"][0]["empty"] and drawn["bars"][0]["height"] == 1
    assert drawn["bars"][-1]["ago"] == 0


def test_an_empty_half_hour_draws_nothing():
    assert live_minutes([0] * 30) is None
    assert live_minutes([]) is None


def test_the_card_carries_the_bars_and_the_number(owner_client, db, website):
    _views(db, website, 3, 4)

    html = owner_client.get(f"/dashboard/website/{website['id']}/live-list").text

    assert "data-live-minutes" in html
    assert "<b>3</b> pageviews in the last half hour" in html
    assert "3 pageviews, 4 min ago" in html


def test_a_quiet_card_has_no_bars(owner_client, website):
    html = owner_client.get(f"/dashboard/website/{website['id']}/live-list").text

    assert "data-live-minutes" not in html
    assert "Nobody is on the site right now" in html


def test_the_api_carries_the_same_minutes(owner_client, db, website):
    _views(db, website, 2, 1)

    data = owner_client.get(f"/api/v1/analytics/realtime/{website['id']}").json()

    assert len(data["per_minute"]) == 30 and data["per_minute"][-2] == 2
