"""What a goal's converters went on to spend.

A goal card said how many converted. For a shop the next question is what
that was worth, and the answer was on another page with no way to tie the
two. The figure is the orders of the goal's converters in the period, and
the ways it can be wrong are the usual ones: counted once per conversion, a
refund that adds, somebody else's orders.
"""
import json
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.services.filters import FilterSet
from app.services.goals_service import goal_revenue

NOW = datetime.now(timezone.utc)
START, END = NOW - timedelta(days=7), NOW + timedelta(minutes=1)


def _pageview(db, website_id, visitor, **values):
    names = "".join(f", {name}" for name in values)
    binds = "".join(f", :{name}" for name in values)
    db.execute(
        text(
            'INSERT INTO pageviews (website_id, path, visitor_hash, "timestamp"'
            f"{names}) VALUES (:w, '/', :v, :t{binds})"
        ),
        {"w": website_id, "v": visitor, "t": NOW - timedelta(hours=2), **values},
    )
    db.commit()


def _conversion(db, website_id, goal_id, visitor):
    db.execute(
        text(
            'INSERT INTO goal_conversions (goal_id, website_id, visitor_hash, "timestamp") '
            "VALUES (:g, :w, :v, :t)"
        ),
        {"g": goal_id, "w": website_id, "v": visitor, "t": NOW - timedelta(hours=1)},
    )
    db.commit()


def _order(db, website_id, visitor, revenue, kind="purchase", transaction=None, currency="SEK", days_ago=0):
    db.execute(
        text(
            "INSERT INTO ecommerce_events (website_id, event_type, event_name, transaction_id, "
            'revenue, currency, visitor_hash, "timestamp") VALUES (:w, :k, :k, :x, :r, :c, :v, :t)'
        ),
        {
            "w": website_id, "k": kind, "x": transaction or f"o-{visitor}-{revenue}", "r": revenue,
            "c": currency, "v": visitor, "t": NOW - timedelta(days=days_ago, hours=1),
        },
    )
    db.commit()


def _second_goal(db, website_id):
    goal_id = db.execute(
        text("INSERT INTO goals (website_id, name, event_name, created_at) VALUES (:w, 'Second', 'second', now()) RETURNING id"),
        {"w": website_id},
    ).scalar()
    db.commit()
    return goal_id


def test_it_is_the_converters_orders_counted_once(db, website, second_website, goal):
    w, g = website["id"], goal["id"]
    other = _second_goal(db, w)
    # Anna converted three times and ordered twice, one part refunded.
    for _ in range(3):
        _conversion(db, w, g, "anna")
    _order(db, w, "anna", 300, transaction="a1")
    _order(db, w, "anna", 100, transaction="a2")
    _order(db, w, "anna", 50, kind="refund", transaction="a2")
    # Bo converted and bought nothing. Cia bought and never converted.
    _conversion(db, w, g, "bo")
    _order(db, w, "cia", 999)
    # Not this goal's: another currency, another month, another website.
    _order(db, w, "anna", 70, currency="EUR")
    _order(db, w, "anna", 60, days_ago=30)
    _order(db, second_website["id"], "anna", 5000)
    # Dan reached both goals and ordered once: he is in both figures.
    _conversion(db, w, g, "dan")
    _conversion(db, w, other, "dan")
    _order(db, w, "dan", 20)

    spent = goal_revenue(db, w, START, END, "SEK")
    assert spent == {
        g: {"orders": 3, "revenue": 370.0, "currency": "SEK"},
        other: {"orders": 1, "revenue": 20.0, "currency": "SEK"},
    }
    # Unasked, it is the currency the website sells the most orders in.
    assert goal_revenue(db, w, START, END) == spent
    assert goal_revenue(db, w, START, END, "eur") == {g: {"orders": 1, "revenue": 70.0, "currency": "EUR"}}
    assert goal_revenue(db, w, START, None, "SEK")[g]["revenue"] == 370.0, "no upper bound"


def test_a_filter_keeps_the_matching_visitors_orders(db, website, goal):
    w, g = website["id"], goal["id"]
    for visitor, country, amount in (("eva", "SE", 100), ("finn", "NO", 40)):
        _pageview(db, w, visitor, country=country)
        _conversion(db, w, g, visitor)
        _order(db, w, visitor, amount)

    assert goal_revenue(db, w, START, END, filters=FilterSet.of(country="SE")) == {
        g: {"orders": 1, "revenue": 100.0, "currency": "SEK"}
    }
    assert goal_revenue(db, w, START, END, "SEK", filters=FilterSet.of(country="DK")) == {}


def _cards(body):
    return json.loads(re.search(r'<script type="application/json" id="goals-data">(.*?)</script>', body, re.S).group(1))


def test_the_page_hands_each_card_its_figure(owner_client, db, website, goal):
    w, g = website["id"], goal["id"]
    quiet = _second_goal(db, w)
    _pageview(db, w, "anna")
    _conversion(db, w, g, "anna")
    _order(db, w, "anna", 349)

    body = owner_client.get(f"/dashboard/website/{w}/goals?range=7d").text
    cards = {card["id"]: card for card in _cards(body)}
    assert (cards[g]["orders"], cards[g]["revenue"], cards[g]["currency"]) == (1, 349.0, "SEK")
    # A goal nobody ordered after carries zeroes, and its card shows no line.
    assert (cards[quiet]["orders"], cards[quiet]["revenue"], cards[quiet]["currency"]) == (0, 0.0, None)
    assert "data-goal-revenue" in body and 'x-show="hasRevenue"' in body
