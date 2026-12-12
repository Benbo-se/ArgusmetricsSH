"""The report mail tells what the period earned: revenue, orders, goals (#218)."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.services.email_reports_service import EmailReportsService

NOW = datetime.now(timezone.utc)


def _view(db, website_id, days_ago=0, visitor=None):
    db.execute(
        text(
            "INSERT INTO pageviews (website_id, path, visitor_hash, timestamp) "
            "VALUES (:w, '/', :v, :t)"
        ),
        {"w": website_id, "v": visitor or uuid.uuid4().hex[:16],
         "t": NOW - timedelta(days=days_ago, hours=1)},
    )


def _goal(db, website_id, name, value=None, currency=None):
    return db.execute(
        text(
            "INSERT INTO goals (website_id, name, event_name, value, currency) "
            "VALUES (:w, :n, :e, :v, :c) RETURNING id"
        ),
        {"w": website_id, "n": name, "e": uuid.uuid4().hex[:8], "v": value, "c": currency},
    ).scalar()


def _convert(db, website_id, goal_id, times, days_ago=0):
    for _ in range(times):
        db.execute(
            text(
                "INSERT INTO goal_conversions (goal_id, website_id, visitor_hash, timestamp) "
                "VALUES (:g, :w, :v, :t)"
            ),
            {"g": goal_id, "w": website_id, "v": uuid.uuid4().hex[:16],
             "t": NOW - timedelta(days=days_ago, hours=1)},
        )


def _order(db, website_id, revenue, days_ago=0, currency="SEK", kind="purchase"):
    db.execute(
        text(
            "INSERT INTO ecommerce_events (website_id, event_type, event_name, transaction_id, "
            'revenue, currency, visitor_hash, "timestamp") VALUES (:w, :k, :k, :x, :r, :c, :v, :t)'
        ),
        {"w": website_id, "k": kind, "x": uuid.uuid4().hex[:8], "r": revenue, "c": currency,
         "v": uuid.uuid4().hex[:16], "t": NOW - timedelta(days=days_ago, hours=1)},
    )


def _report(db, website):
    service = EmailReportsService(db)
    data = service.generate_report_data(website["id"], "weekly")
    site = type("Site", (), {"id": website["id"], "name": "Test site", "domain": website["domain"]})
    return data, service.generate_report_html(site, data)


def test_goals_are_counted_against_the_week_before(db, website):
    w = website["id"]
    _view(db, w)
    lead = _goal(db, w, "Lead", 500, "SEK")
    news = _goal(db, w, "Newsletter")
    quiet = _goal(db, w, "Never")
    _convert(db, w, lead, 4)
    _convert(db, w, lead, 2, days_ago=8)
    _convert(db, w, news, 1)
    db.commit()

    data, page = _report(db, website)
    by_name = {g["name"]: g for g in data["goals"]}
    assert set(by_name) == {"Lead", "Newsletter"}, "a goal that never converted is not news"
    assert by_name["Lead"] == {
        "name": "Lead", "conversions": 4, "previous": 2, "worth": 2000.0, "currency": "SEK",
    }
    assert [g["name"] for g in data["goals"]] == ["Lead", "Newsletter"], "most conversions first"
    assert "4 conversions, worth 2,000 SEK (up 100% on the week before)" in page
    assert "1 conversion (none the period before)" in page
    assert quiet and "Never" not in page


def test_a_goal_that_went_quiet_still_shows(db, website):
    w = website["id"]
    _view(db, w)
    lead = _goal(db, w, "Lead")
    _convert(db, w, lead, 3, days_ago=9)
    db.commit()
    data, page = _report(db, website)
    assert data["goals"][0]["conversions"] == 0
    assert "0 conversions (down 100% on the week before)" in page


def test_revenue_is_net_and_compared(db, website):
    w = website["id"]
    _view(db, w)
    _order(db, w, 1000)
    _order(db, w, 500)
    _order(db, w, 250, kind="refund")
    _order(db, w, 625, days_ago=10)
    db.commit()

    data, page = _report(db, website)
    assert data["revenue"] == {
        "currency": "SEK", "amount": 1250.0, "orders": 2,
        "previous_amount": 625.0, "previous_orders": 1,
    }
    assert "1,250 SEK" in page
    assert "up 100% on the week before" in page


def test_a_site_without_goals_or_a_shop_reads_as_before(db, website):
    _view(db, website["id"])
    db.commit()
    data, page = _report(db, website)
    assert data["goals"] == []
    assert data["revenue"] is None
    assert "Revenue" not in page and "Goals" not in page


def test_a_goal_name_is_escaped(db, website):
    w = website["id"]
    _view(db, w)
    goal = _goal(db, w, "<b>Lead</b>")
    _convert(db, w, goal, 1)
    db.commit()
    _, page = _report(db, website)
    assert "<b>Lead</b>" not in page
    assert "&lt;b&gt;Lead&lt;/b&gt;" in page


def test_another_websites_goals_and_orders_stay_out(db, website, second_website):
    _view(db, website["id"])
    theirs = _goal(db, second_website["id"], "Their goal")
    _convert(db, second_website["id"], theirs, 5)
    _order(db, second_website["id"], 9999)
    db.commit()
    data, page = _report(db, website)
    assert data["goals"] == [] and data["revenue"] is None
    assert "Their goal" not in page and "9,999" not in page
