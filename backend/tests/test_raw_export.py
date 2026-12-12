"""The raw export: every row, of every kind, streamed (#226).

It stopped at 10,000 pageviews and had no events, conversions or orders.
"""
import csv
import io
import json

import pytest
from sqlalchemy import text

from app.services import raw_export

WINDOW = "start_date=2020-01-01&end_date=2099-01-01"


def _url(website, fmt, kind=None):
    tail = f"&kind={kind}" if kind else ""
    return f"/api/v1/analytics/export/{website['id']}/{fmt}?{WINDOW}{tail}"


def _csv(response):
    assert response.status_code == 200, response.text
    return list(csv.reader(io.StringIO(response.text)))


def _views(db, website, count, same_time=False, **columns):
    extra = "".join(f", {c}" for c in columns)
    marks = "".join(f", :{c}" for c in columns)
    when = "now() - interval '1 hour'" if same_time else "now() - make_interval(secs => g)"
    db.execute(
        text(
            f"INSERT INTO pageviews (website_id, path, visitor_hash, timestamp{extra}) "
            f"SELECT :w, '/p' || g, md5(g::text), {when}{marks} FROM generate_series(1, :n) g"
        ),
        {"w": website["id"], "n": count, **columns},
    )
    db.commit()


class TestPageviews:
    def test_more_than_the_old_cap_of_ten_thousand(self, owner_client, db, website):
        _views(db, website, 10_050)

        rows = _csv(owner_client.get(_url(website, "csv")))

        assert len(rows) == 1 + 10_050

    def test_rows_with_the_same_time_cross_a_batch_once_each(
        self, owner_client, db, website, monkeypatch
    ):
        monkeypatch.setattr(raw_export, "BATCH", 10)
        _views(db, website, 25, same_time=True)

        rows = _csv(owner_client.get(_url(website, "csv")))[1:]

        assert sorted(r[1] for r in rows) == sorted(f"/p{g}" for g in range(1, 26))

    def test_the_columns_are_the_ones_it_always_had(self, owner_client, db, website):
        _views(db, website, 1)

        header = _csv(owner_client.get(_url(website, "csv")))[0]

        assert header == [
            "Timestamp", "Path", "Referrer", "Country", "Device", "Browser", "Visitor Hash",
            "Browser Version", "OS", "OS Version", "Language", "Hostname",
        ]

    def test_the_json_keeps_its_keys_and_has_no_visitor_hash(
        self, owner_client, db, website, monkeypatch
    ):
        monkeypatch.setattr(raw_export, "BATCH", 3)
        _views(db, website, 7)

        data = owner_client.get(_url(website, "json")).json()

        assert data["total_pageviews"] == data["total"] == 7
        assert data["kind"] == "pageviews"
        assert len(data["pageviews"]) == 7
        assert "visitor_hash" not in data["pageviews"][0]
        assert data["pageviews"][0]["path"] == "/p1", "newest first"

    def test_hosting_traffic_is_left_out_as_on_the_dashboard(self, owner_client, db, website):
        _views(db, website, 3)
        _views(db, website, 2, traffic_class="datacenter")

        assert owner_client.get(_url(website, "json")).json()["total"] == 3

    def test_an_empty_period_is_still_a_document(self, owner_client, website):
        data = owner_client.get(_url(website, "json")).json()

        assert data["pageviews"] == [] and data["total"] == 0
        assert _csv(owner_client.get(_url(website, "csv")))[0][0] == "Timestamp"


class TestTheOtherKinds:
    def test_events_with_their_properties(self, owner_client, db, website):
        db.execute(
            text("INSERT INTO custom_events (website_id, event_name, properties, path, visitor_hash, timestamp) "
                 "VALUES (:w, 'signup', CAST(:p AS jsonb), '/join', 'v1', now())"),
            {"w": website["id"], "p": json.dumps({"plan": "pro"})},
        )
        db.commit()

        rows = _csv(owner_client.get(_url(website, "csv", "events")))
        data = owner_client.get(_url(website, "json", "events")).json()

        assert rows[0][:3] == ["Timestamp", "Event", "Properties"]
        assert rows[1][1:4] == ["signup", '{"plan": "pro"}', "/join"]
        assert data["events"][0]["properties"] == {"plan": "pro"}
        assert data["kind"] == "events" and "total_pageviews" not in data

    def test_conversions_with_the_goals_name(self, owner_client, db, website):
        goal = db.execute(
            text("INSERT INTO goals (website_id, name, event_name, created_at) "
                 "VALUES (:w, 'Order placed', 'order', now()) RETURNING id"),
            {"w": website["id"]},
        ).scalar()
        db.execute(
            text("INSERT INTO goal_conversions (goal_id, website_id, visitor_hash, timestamp) "
                 "VALUES (:g, :w, 'v1', now()), (:g, :w, 'v2', now())"),
            {"g": goal, "w": website["id"]},
        )
        db.commit()

        data = owner_client.get(_url(website, "json", "conversions")).json()

        assert data["total"] == 2
        assert data["conversions"][0] == {
            "timestamp": data["conversions"][0]["timestamp"], "goal_id": goal, "goal": "Order placed",
        }

    def test_shop_events_keep_their_numbers(self, owner_client, db, website):
        db.execute(
            text("INSERT INTO ecommerce_events (website_id, event_type, event_name, transaction_id, "
                 "revenue, currency, visitor_hash, timestamp) VALUES "
                 "(:w, 'purchase', 'purchase', 'o-1', 349.50, 'SEK', 'v1', now() - interval '1 minute'), "
                 "(:w, 'refund', 'refund', 'o-1', 100.00, 'SEK', 'v1', now())"),
            {"w": website["id"]},
        )
        db.commit()

        rows = _csv(owner_client.get(_url(website, "csv", "ecommerce")))
        data = owner_client.get(_url(website, "json", "ecommerce")).json()

        revenue = rows[0].index("Revenue")
        types = rows[0].index("Type")
        assert [(r[types], r[revenue]) for r in rows[1:]] == [("refund", "100.00"), ("purchase", "349.50")]
        assert data["ecommerce"][1]["revenue"] == 349.5
        assert data["ecommerce"][1]["transaction_id"] == "o-1"

    @pytest.mark.parametrize("fmt", ["csv", "json"])
    def test_an_unknown_kind_is_refused(self, owner_client, website, fmt):
        response = owner_client.get(_url(website, fmt, "visitors"))

        assert response.status_code == 422


def test_the_settings_page_offers_it(owner_client, website):
    html = owner_client.get(f"/dashboard/website/{website['id']}/settings").text

    assert "data-export-form" in html
    assert f'action="/api/v1/analytics/export/{website["id"]}/csv"' in html
    assert 'value="conversions"' in html
