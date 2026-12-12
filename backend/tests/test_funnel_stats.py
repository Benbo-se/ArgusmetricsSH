"""Funnels, counted from pageviews and events when they are read (#209).

A step counts the visitors who got there through every earlier step, so a
later step never holds more people than an earlier one. A step is a page,
with * for anything, or a custom event. An ordered funnel also asks that the
steps came in that order.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.models.funnel import Funnel
from app.services.funnel_stats import funnel_stats, like_pattern

NOW = datetime(2026, 3, 15, 12, 0, 0, tzinfo=timezone.utc)
STEPS = [
    {"step": 1, "name": "Product", "path": "/product"},
    {"step": 2, "name": "Cart", "path": "/cart"},
    {"step": 3, "name": "Checkout", "path": "/checkout"},
]


def make_funnel(db, website_id, steps=STEPS, ordered=False):
    funnel = Funnel(website_id=website_id, name="Checkout", steps=steps, ordered=ordered, is_active=True)
    db.add(funnel)
    db.commit()
    return funnel


def visit(db, website, visitor, path, ago=timedelta(days=1), **columns):
    names = ", ".join(["website_id", "path", "visitor_hash", "timestamp", *columns])
    marks = ", ".join([":w", ":p", ":v", ":t", *(f":{c}" for c in columns)])
    db.execute(text(f"INSERT INTO pageviews ({names}) VALUES ({marks})"),
               {"w": website["id"], "p": path, "v": visitor, "t": NOW - ago, **columns})
    db.commit()


def event(db, website, visitor, name, ago=timedelta(days=1)):
    db.execute(
        text("INSERT INTO custom_events (website_id, event_name, visitor_hash, timestamp) "
             "VALUES (:w, :n, :v, :t)"),
        {"w": website["id"], "n": name, "v": visitor, "t": NOW - ago},
    )
    db.commit()


def counts(stats):
    return [s["visitors"] for s in stats["steps"]]


def test_each_step_counts_only_visitors_through_every_earlier_step(db, website):
    f = make_funnel(db, website["id"])
    for v in ("a", "b", "c", "skipper"):
        visit(db, website, v, "/product")
    for v in ("a", "b"):
        visit(db, website, v, "/cart")
    visit(db, website, "a", "/checkout")
    visit(db, website, "searcher", "/checkout")     # straight to checkout
    visit(db, website, "skipper", "/checkout")      # past the cart without it

    stats = funnel_stats(db, f, now=NOW)

    assert counts(stats) == [4, 2, 1]
    assert stats["total_visitors"] == 4
    assert [s["conversion_rate"] for s in stats["steps"]] == [100.0, 50.0, 25.0]


def test_history_from_before_the_funnel_was_made_counts(db, website):
    """Nothing is recorded for a funnel any more, so it has the past."""
    visit(db, website, "early", "/product", ago=timedelta(days=5))
    visit(db, website, "early", "/cart", ago=timedelta(days=5))
    f = make_funnel(db, website["id"])

    assert counts(funnel_stats(db, f, now=NOW)) == [1, 1, 0]


def test_an_ordered_funnel_asks_for_the_order(db, website):
    f = make_funnel(db, website["id"], ordered=True)
    # in order
    visit(db, website, "a", "/product", ago=timedelta(hours=3))
    visit(db, website, "a", "/cart", ago=timedelta(hours=2))
    visit(db, website, "a", "/checkout", ago=timedelta(hours=1))
    # the cart first, then the product, then checkout: not through the cart
    # after the product
    visit(db, website, "b", "/cart", ago=timedelta(hours=3))
    visit(db, website, "b", "/product", ago=timedelta(hours=2))
    visit(db, website, "b", "/checkout", ago=timedelta(hours=1))
    # back to the cart later counts: there is a cart visit after the product
    visit(db, website, "c", "/cart", ago=timedelta(hours=4))
    visit(db, website, "c", "/product", ago=timedelta(hours=3))
    visit(db, website, "c", "/cart", ago=timedelta(hours=2))

    stats = funnel_stats(db, f, now=NOW)

    assert counts(stats) == [3, 2, 1]
    assert stats["ordered"] is True
    assert counts(funnel_stats(db, make_funnel(db, website["id"]), now=NOW)) == [3, 3, 2]


def test_a_step_can_be_a_pattern_or_an_event(db, website):
    f = make_funnel(db, website["id"], steps=[
        {"step": 1, "name": "Any product", "path": "/product/*"},
        {"step": 2, "name": "Signed up", "event": "signup"},
    ])
    visit(db, website, "a", "/product/blue-mug?utm_source=x")
    visit(db, website, "b", "/product/red/")
    visit(db, website, "c", "/products")            # not under /product/
    event(db, website, "a", "signup")
    event(db, website, "c", "signup")

    assert counts(funnel_stats(db, f, now=NOW)) == [2, 1]


def test_a_page_pattern_escapes_like_wildcards():
    assert like_pattern("/50%_off/*") == "/50\\%\\_off/%"


def test_hosting_traffic_is_not_a_visitor_in_the_funnel(db, website):
    f = make_funnel(db, website["id"])
    visit(db, website, "crawler", "/product", traffic_class="datacenter")
    visit(db, website, "person", "/product")

    assert counts(funnel_stats(db, f, now=NOW))[0] == 1


def test_the_period_and_the_one_before_it(db, website):
    f = make_funnel(db, website["id"])
    visit(db, website, "old", "/product", ago=timedelta(days=40))
    visit(db, website, "old", "/cart", ago=timedelta(days=40))
    visit(db, website, "older", "/product", ago=timedelta(days=45))
    visit(db, website, "new", "/product")

    stats = funnel_stats(db, f, days=30, now=NOW)

    assert counts(stats) == [1, 0, 0]
    assert [s["previous_visitors"] for s in stats["steps"]] == [2, 1, 0]
    assert stats["previous"] == {"total_visitors": 2, "completed": 0, "conversion_rate": 0}


def test_nobody_yet(db, website):
    f = make_funnel(db, website["id"])
    stats = funnel_stats(db, f, now=NOW)
    assert counts(stats) == [0, 0, 0]
    assert [s["conversion_rate"] for s in stats["steps"]] == [0, 0, 0]


def test_the_api_takes_events_patterns_and_the_order(owner_client, website):
    response = owner_client.post(f"/api/v1/funnels?website_id={website['id']}", json={
        "name": "Signup", "ordered": True,
        "steps": [{"step": 1, "name": "Pricing", "path": "/pricing/"},
                  {"step": 2, "name": "Signed up", "event": "signup"}],
    })

    assert response.status_code == 200, response.text
    data = response.json()
    assert data["ordered"] is True
    assert data["steps"] == [{"step": 1, "name": "Pricing", "path": "/pricing"},
                             {"step": 2, "name": "Signed up", "event": "signup"}]


def test_a_step_that_is_neither_or_both_is_refused(owner_client, website):
    for step in ({"step": 1, "name": "X"}, {"step": 1, "name": "X", "path": "/a", "event": "b"}):
        response = owner_client.post(f"/api/v1/funnels?website_id={website['id']}", json={
            "name": "F", "steps": [step, {"step": 2, "name": "Y", "path": "/y"}],
        })
        assert response.status_code == 422
        assert "a page or an event" in response.text


def test_what_the_finishers_spent(db, website):
    f = make_funnel(db, website["id"], steps=STEPS[:2])
    for v in ("a", "b"):
        visit(db, website, v, "/product")
    visit(db, website, "a", "/cart")
    for visitor, kind, order, amount in (("a", "purchase", "o1", 300), ("a", "refund", "o1", 50),
                                         ("b", "purchase", "o2", 999)):
        db.execute(
            text("INSERT INTO ecommerce_events (website_id, event_type, event_name, transaction_id, "
                 "revenue, currency, visitor_hash, timestamp) VALUES (:w, :k, :k, :o, :r, 'SEK', :v, :t)"),
            {"w": website["id"], "k": kind, "o": order, "r": amount, "v": visitor, "t": NOW - timedelta(hours=20)},
        )
    db.commit()

    stats = funnel_stats(db, f, now=NOW)

    assert stats["revenue"] == {"orders": 1, "revenue": 250.0, "currency": "SEK"}, (
        "only the one who finished, net of the refund"
    )


def test_no_orders_no_revenue(db, website):
    f = make_funnel(db, website["id"])
    visit(db, website, "a", "/product")
    assert funnel_stats(db, f, now=NOW)["revenue"] is None
