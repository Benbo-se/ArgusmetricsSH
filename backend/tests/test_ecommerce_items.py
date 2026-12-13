"""A purchase of several products (#181).

An event carried one product and a purchase was claimed once per transaction,
so the second line of an order was refused as a duplicate. A purchase can now
carry its lines, and Top Products sums them at quantity times unit price
while every revenue figure still sums the order's total.
"""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import text

from app.services.ecommerce_service import EcommerceService
from tests.test_server_events import make_token, one

URL = "/api/v1/analytics/track-ecommerce"
BROWSER = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36"

BASKET = [
    {"product_id": "MUG", "product_name": "Mug", "quantity": 2, "price": 120},
    {"product_id": "BEANS", "product_name": "Beans 500 g", "product_category": "Coffee", "price": 159},
]


def _window():
    now = datetime.now(timezone.utc)
    return now - timedelta(days=1), now + timedelta(days=1)


def _buy(client, website, items=BASKET, revenue=399, **extra):
    return client.post(URL, headers={"User-Agent": BROWSER}, json={
        "tracking_code": website["tracking_code"], "event_type": "purchase",
        "transaction_id": f"order-{uuid.uuid4().hex[:10]}", "revenue": revenue,
        "currency": "SEK", "items": items, **extra,
    })


def _products(db, website):
    start, end = _window()
    return {p["product_id"]: p for p in
            EcommerceService(db).get_top_products(website["id"], start, end, currency="SEK")["products"]}


def test_every_line_of_an_order_is_a_product_sold(client, db, website):
    assert _buy(client, website).status_code == 200

    products = _products(db, website)
    assert products["MUG"]["units_sold"] == 2
    assert products["MUG"]["total_revenue"] == Decimal("240")
    assert products["BEANS"]["units_sold"] == 1
    assert products["BEANS"]["total_revenue"] == Decimal("159")
    assert products["BEANS"]["product_category"] == "Coffee"


def test_the_order_is_still_one_order_at_its_total(client, db, website):
    _buy(client, website)
    start, end = _window()
    stats = EcommerceService(db).get_revenue_stats(website["id"], start, end, "SEK")
    assert stats["total_transactions"] == 1
    assert stats["total_revenue"] == Decimal("399")


def test_a_single_product_purchase_counts_as_before(client, db, website):
    r = client.post(URL, headers={"User-Agent": BROWSER}, json={
        "tracking_code": website["tracking_code"], "event_type": "purchase",
        "transaction_id": f"order-{uuid.uuid4().hex[:10]}", "revenue": 99, "currency": "SEK",
        "product_id": "MUG", "product_name": "Mug",
    })
    assert r.status_code == 200
    _buy(client, website)

    mug = _products(db, website)["MUG"]
    assert mug["units_sold"] == 3
    assert mug["total_revenue"] == Decimal("339")


def test_a_retried_order_writes_its_lines_once(client, db, website):
    transaction = f"order-{uuid.uuid4().hex[:10]}"
    for _ in range(2):
        assert _buy(client, website, transaction_id=transaction).status_code == 200
    db.execute(text("SELECT set_config('app.context', 'job', true)"))
    lines = db.execute(text("SELECT count(*) FROM ecommerce_items WHERE transaction_id = :t"),
                       {"t": transaction}).scalar()
    assert lines == 2


def test_lines_belong_to_a_purchase_only(client, website):
    r = client.post(URL, json={
        "tracking_code": website["tracking_code"], "event_type": "add_to_cart",
        "currency": "SEK", "items": BASKET,
    })
    assert r.status_code == 422
    assert "only be sent with a purchase" in r.text


def test_a_line_needs_a_name_and_a_price(client, website):
    assert _buy(client, website, items=[{"product_name": "Mug"}]).status_code == 422
    assert _buy(client, website, items=[{"price": 10}]).status_code == 422
    assert _buy(client, website, items=[{"product_name": "Mug", "price": 10, "quantity": 0}]).status_code == 422
    assert _buy(client, website, items=[{"product_name": "x", "price": 1}] * 51).status_code == 422


def test_a_server_can_send_the_lines_too(client, db, website):
    token = make_token(db, website["id"])
    result = one(client, token, {
        "type": "ecommerce", "event_type": "purchase",
        "transaction_id": f"order-{uuid.uuid4().hex[:8]}", "revenue": "399", "currency": "SEK",
        "items": BASKET,
    })
    assert result["status"] == "recorded", result
    assert _products(db, website)["MUG"]["units_sold"] == 2
