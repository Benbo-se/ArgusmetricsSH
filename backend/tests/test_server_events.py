"""The event API for servers (#211).

A server reporting an order used to be one visitor called python-requests,
refused as a bot. Now it sends the visitor's own address and user agent in
the body, under a token minted for that, and the event lands on the same
daily visitor the browser's pageviews did. That last part is the point: it
is what lets "which campaign did the orders come from" be answered when the
order is only certain on the server.
"""
import uuid

import pytest
from sqlalchemy import text

from app.services.filters import FilterSet
from app.services.goals_service import goal_conversion_stats
from app.services.token_service import TokenService
from tests.conftest import count, reason

URL = "/api/v1/analytics/events"
PERSON = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36"
CRAWLER = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
ADDRESS = "81.230.14.7"
VISITOR = {"ip": ADDRESS, "user_agent": PERSON}


def make_token(db, website_id, scope="events"):
    raw = f"test-{uuid.uuid4().hex}"
    db.execute(
        text(
            "INSERT INTO api_tokens (website_id, name, token, scope, created_at) "
            "VALUES (:w, 'test', :t, :s, now())"
        ),
        {"w": website_id, "t": TokenService.hash_token(raw), "s": scope},
    )
    db.commit()
    return raw


@pytest.fixture
def token(db, website):
    return make_token(db, website["id"])


def send(client, token, *events, headers=None):
    sent = dict(headers or {})
    if token is not None:
        sent.setdefault("Authorization", f"Bearer {token}")
    return client.post(URL, json={"events": list(events)}, headers=sent)


def one(client, token, event):
    """Send one event and return what became of it."""
    response = send(client, token, event)
    assert response.status_code == 200, response.text[:300]
    return response.json()["results"][0]


def purchase(**extra):
    return {
        "type": "ecommerce", "event_type": "purchase",
        "transaction_id": f"order-{uuid.uuid4().hex[:8]}",
        "revenue": "349.00", "currency": "SEK", **extra,
    }


class TestWhoMaySend:
    def test_no_token_is_refused(self, client, website):
        response = send(client, None, {"type": "event", "name": "signup"})

        assert response.status_code == 401
        assert "events token is required" in reason(response)

    def test_an_unknown_token_is_refused(self, client, website):
        response = send(client, "nothing-like-a-token", {"type": "event", "name": "signup"})

        assert response.status_code == 401
        assert "not a valid events token" in reason(response)

    def test_a_token_that_reads_cannot_write(self, client, db, website):
        """The read token is the one pasted into assistants and scripts."""
        reading = make_token(db, website["id"], scope="read")

        response = send(client, reading, {"type": "event", "name": "signup"})

        assert response.status_code == 401
        assert count(db, "custom_events", website_id=website["id"]) == 0

    def test_a_token_that_writes_cannot_read(self, client, token, website):
        response = client.get(
            f"/api/v1/analytics/stats/{website['id']}", headers={"X-API-Token": token}
        )

        assert response.status_code == 401
        assert "invalid api token" in reason(response)

    def test_the_other_header_works_too(self, client, db, token, website):
        response = client.post(
            URL, json={"events": [{"type": "event", "name": "signup"}]},
            headers={"X-API-Token": token},
        )

        assert response.status_code == 200
        assert count(db, "custom_events", website_id=website["id"]) == 1

    def test_it_writes_to_its_own_website_only(self, client, db, token, website, second_website):
        one(client, token, {"type": "event", "name": "signup"})

        assert count(db, "custom_events", website_id=website["id"]) == 1
        assert count(db, "custom_events", website_id=second_website["id"]) == 0

    def test_a_switched_off_website_takes_nothing(self, client, db, token, website):
        db.execute(text("UPDATE websites SET is_active = false WHERE id = :w"), {"w": website["id"]})
        db.commit()

        response = send(client, token, {"type": "event", "name": "signup"})

        assert response.status_code == 401

    def test_using_it_is_noted(self, client, db, token, website):
        one(client, token, {"type": "event", "name": "signup"})

        used = db.execute(
            text("SELECT last_used_at FROM api_tokens WHERE website_id = :w"),
            {"w": website["id"]},
        ).scalar()
        assert used is not None

    def test_it_runs_as_the_browser_endpoints_do(self, client, db, token, website):
        """Allowed to insert events, never to read a customer's data."""
        from app.database import RLS_INFO_KEY

        one(client, token, {"type": "event", "name": "signup"})

        assert db.info[RLS_INFO_KEY]["context"] == "tracking"
        assert db.info[RLS_INFO_KEY]["website_id"] == str(website["id"])

    def test_the_owner_mints_one_through_the_api(self, owner_client, db, website):
        response = owner_client.post(
            f"/api/v1/analytics/tokens?website_id={website['id']}",
            json={"name": "Shop backend", "scope": "events"},
        )

        assert response.status_code == 201, response.text[:300]
        assert response.json()["scope"] == "events"
        result = one(owner_client, response.json()["token"], {"type": "event", "name": "signup"})
        assert result["status"] == "recorded"

    def test_a_token_reads_unless_it_says_otherwise(self, owner_client, website):
        response = owner_client.post(
            f"/api/v1/analytics/tokens?website_id={website['id']}", json={"name": "Reports"},
        )

        assert response.json()["scope"] == "read"

    def test_no_third_kind(self, owner_client, website):
        response = owner_client.post(
            f"/api/v1/analytics/tokens?website_id={website['id']}",
            json={"name": "Both", "scope": "read,events"},
        )

        assert response.status_code == 422


class TestTheVisitorIsTheOneDescribed:
    def test_a_pageview_is_stored_as_that_visitors(self, client, db, token, website):
        result = one(client, token, {
            "type": "pageview", "path": "/menu", "referrer": "https://www.google.com/",
            "utm_campaign": "lunch", "language": "sv-SE", **VISITOR,
        })

        assert result == {"status": "recorded", "detail": None}
        row = db.execute(
            text(
                "SELECT browser, device_type, utm_campaign, language FROM pageviews "
                "WHERE website_id = :w AND path = '/menu'"
            ),
            {"w": website["id"]},
        ).one()
        assert (row.browser, row.device_type, row.utm_campaign) == ("Chrome", "desktop", "lunch")

    def test_it_is_the_visitor_the_browser_was(self, client, db, token, website, monkeypatch):
        """The same address and user agent, by either road, is one visitor."""
        monkeypatch.setattr("app.routers.analytics.get_client_ip", lambda request: ADDRESS)
        client.post(
            "/api/v1/analytics/track",
            json={"tracking_code": website["tracking_code"], "path": "/menu"},
            headers={"User-Agent": PERSON},
        )

        one(client, token, {"type": "event", "name": "order_confirmed", **VISITOR})

        browser = db.execute(
            text("SELECT visitor_hash FROM pageviews WHERE website_id = :w"), {"w": website["id"]}
        ).scalar()
        server = db.execute(
            text("SELECT visitor_hash FROM custom_events WHERE website_id = :w"), {"w": website["id"]}
        ).scalar()
        assert browser == server

    def test_so_a_campaign_filter_finds_the_order(self, client, db, token, website, goal, monkeypatch):
        """What the whole endpoint is for.

        Two visitors, one from the campaign. Both order, and the orders are
        reported by the server. Filtered to the campaign, one converted.
        """
        other = "90.224.3.9"
        for address, campaign in ((ADDRESS, "lunch"), (other, None)):
            monkeypatch.setattr("app.routers.analytics.get_client_ip", lambda request, a=address: a)
            client.post(
                "/api/v1/analytics/track",
                json={"tracking_code": website["tracking_code"], "path": "/menu",
                      **({"utm_campaign": campaign} if campaign else {})},
                headers={"User-Agent": PERSON},
            )

        response = send(
            client, token,
            {"type": "event", "name": goal["event_name"], **VISITOR},
            {"type": "event", "name": goal["event_name"], "ip": other, "user_agent": PERSON},
        )
        assert [r["detail"] for r in response.json()["results"]] == [
            "Recorded custom event and goal conversion"
        ] * 2

        from datetime import datetime, timedelta, timezone
        from app.database import set_rls_context

        set_rls_context(db, context="user", user_email=website["email"])
        since = datetime.now(timezone.utc) - timedelta(days=1)
        everyone = goal_conversion_stats(db, website["id"], since)
        campaign = goal_conversion_stats(
            db, website["id"], since, filters=FilterSet.of(utm_campaign="lunch")
        )
        assert everyone["goals"][goal["id"]]["conversions"] == 2
        assert campaign["goals"][goal["id"]]["conversions"] == 1
        assert (everyone["visitors"], campaign["visitors"]) == (2, 1)

    def test_the_address_and_user_agent_are_not_kept(self, client, db, token, website):
        one(client, token, {"type": "pageview", "path": "/menu", **VISITOR})
        one(client, token, purchase(**VISITOR))

        for table in ("pageviews", "ecommerce_events"):
            row = db.execute(
                text(f"SELECT row_to_json(t)::text FROM {table} t WHERE website_id = :w"),
                {"w": website["id"]},
            ).scalar()
            assert ADDRESS not in row
            assert "AppleWebKit" not in row


class TestAnEventNobodyWasThereFor:
    """A payment provider's webhook has no visitor to describe."""

    def test_a_purchase_is_recorded(self, client, db, token, website):
        result = one(client, token, purchase())

        assert result["status"] == "recorded"
        row = db.execute(
            text(
                "SELECT revenue, currency, country, device_type, browser, visitor_hash "
                "FROM ecommerce_events WHERE website_id = :w"
            ),
            {"w": website["id"]},
        ).one()
        assert (str(row.revenue), row.currency) == ("349.00", "SEK")
        # Nothing guessed about a device or a place nobody told us.
        assert (row.country, row.device_type, row.browser) == (None, None, None)
        assert len(row.visitor_hash) == 64

    def test_two_of_them_are_two_visitors(self, client, db, token, website):
        send(client, token, purchase(), purchase())

        hashes = db.execute(
            text("SELECT visitor_hash FROM ecommerce_events WHERE website_id = :w"),
            {"w": website["id"]},
        ).scalars().all()
        assert len(set(hashes)) == 2

    def test_an_event_converts_its_goal_as_one_visitor(self, client, db, token, website, goal):
        result = one(client, token, {"type": "event", "name": goal["event_name"]})

        assert result["detail"] == "Recorded custom event and goal conversion"
        event = db.execute(
            text("SELECT visitor_hash FROM custom_events WHERE website_id = :w"), {"w": website["id"]}
        ).scalar()
        conversion = db.execute(
            text("SELECT visitor_hash FROM goal_conversions WHERE website_id = :w"), {"w": website["id"]}
        ).scalar()
        assert event == conversion

    def test_they_cannot_push_a_rate_past_everyone(self, client, db, token, website, goal, monkeypatch):
        """One visitor on the site, three orders by webhook: not 300 %."""
        from datetime import datetime, timedelta, timezone
        from app.database import set_rls_context

        monkeypatch.setattr("app.routers.analytics.get_client_ip", lambda request: ADDRESS)
        client.post(
            "/api/v1/analytics/track",
            json={"tracking_code": website["tracking_code"], "path": "/menu"},
            headers={"User-Agent": PERSON},
        )
        send(client, token, *[{"type": "event", "name": goal["event_name"]}] * 3)

        set_rls_context(db, context="user", user_email=website["email"])
        stats = goal_conversion_stats(
            db, website["id"], datetime.now(timezone.utc) - timedelta(days=1)
        )
        assert stats["goals"][goal["id"]]["conversions"] == 3
        assert stats["goals"][goal["id"]]["rate"] == 100.0

    def test_a_pageview_needs_its_visitor(self, client, token, website):
        response = send(client, token, {"type": "pageview", "path": "/menu"})

        assert response.status_code == 422
        assert "needs the visitor" in response.text

    def test_half_a_visitor_is_a_mistake(self, client, token, website):
        response = send(client, token, {"type": "event", "name": "signup", "ip": ADDRESS})

        assert response.status_code == 422
        assert "go together" in response.text


class TestWhatIsLeftOut:
    def test_a_crawler_is_skipped_and_the_caller_is_told(self, client, db, token, website):
        result = one(client, token, {
            "type": "pageview", "path": "/menu", "ip": ADDRESS, "user_agent": CRAWLER,
        })

        assert result["status"] == "skipped"
        assert result["detail"].startswith("Bot")
        assert count(db, "pageviews", website_id=website["id"]) == 0

    def test_so_is_a_server_that_sends_its_own_user_agent(self, client, db, token, website):
        """The mistake the first integration will make."""
        result = one(client, token, {
            "type": "event", "name": "signup", "ip": ADDRESS, "user_agent": "python-requests/2.32",
        })

        assert result["status"] == "skipped"
        assert count(db, "custom_events", website_id=website["id"]) == 0

    def test_a_hosting_address_orders_nothing(self, client, db, token, website):
        db.execute(text("DELETE FROM hosting_network_ranges"))
        db.execute(text(
            "INSERT INTO hosting_network_ranges (start_ip, end_ip) VALUES ('5.9.0.0', '5.9.255.255')"
        ))
        db.commit()

        result = one(client, token, purchase(ip="5.9.12.1", user_agent=PERSON))

        assert result == {"status": "skipped", "detail": "Hosting provider address"}
        assert count(db, "ecommerce_events", website_id=website["id"]) == 0

    def test_a_hosting_pageview_is_stored_with_its_label(self, client, db, token, website):
        db.execute(text("DELETE FROM hosting_network_ranges"))
        db.execute(text(
            "INSERT INTO hosting_network_ranges (start_ip, end_ip) VALUES ('5.9.0.0', '5.9.255.255')"
        ))
        db.commit()

        result = one(client, token, {
            "type": "pageview", "path": "/menu", "ip": "5.9.12.1", "user_agent": PERSON,
        })

        assert result == {
            "status": "recorded", "detail": "Hosting provider address: stored, not counted",
        }

    def test_an_unverified_domain_is_refused_with_the_reason(self, client, db, token, website):
        db.execute(text("UPDATE websites SET is_verified = false WHERE id = :w"), {"w": website["id"]})
        db.commit()

        result = one(client, token, {"type": "event", "name": "signup"})

        assert result["status"] == "refused"
        assert "not verified" in result["detail"].lower()


class TestABatch:
    def test_each_event_gets_its_answer_in_order(self, client, db, token, website):
        response = send(
            client, token,
            {"type": "pageview", "path": "/menu", **VISITOR},
            {"type": "pageview", "path": "/menu", "ip": ADDRESS, "user_agent": CRAWLER},
            {"type": "event", "name": "signup", **VISITOR},
            purchase(**VISITOR),
        )

        body = response.json()
        assert [r["status"] for r in body["results"]] == [
            "recorded", "skipped", "recorded", "recorded",
        ]
        assert (body["recorded"], body["skipped"], body["refused"]) == (3, 1, 0)

    def test_an_order_sent_twice_counts_once(self, client, db, token, website):
        order = purchase(**VISITOR)

        first = one(client, token, order)
        second = one(client, token, order)

        assert first["status"] == "recorded"
        assert second == {"status": "recorded", "detail": "Duplicate transaction ignored"}
        assert count(db, "ecommerce_events", website_id=website["id"]) == 1

    def test_no_more_than_a_hundred(self, client, token, website):
        response = send(client, token, *[{"type": "event", "name": "signup"}] * 101)

        assert response.status_code == 422

    def test_an_empty_batch_is_a_mistake(self, client, token, website):
        assert send(client, token).status_code == 422


class TestMistakesAreSaidOutLoud:
    def test_a_misspelt_field_is_refused(self, client, db, token, website):
        """`value` for `revenue` used to mean a month of orders without amounts."""
        order = purchase()
        order["value"] = order.pop("revenue")

        response = send(client, token, order)

        assert response.status_code == 422
        assert count(db, "ecommerce_events", website_id=website["id"]) == 0

    def test_a_purchase_needs_its_amount_and_its_id(self, client, token, website):
        response = send(client, token, {"type": "ecommerce", "event_type": "purchase"})

        assert response.status_code == 422
        assert "transaction_id is required" in response.text

    def test_a_field_of_another_type_is_refused(self, client, token, website):
        response = send(client, token, {"type": "event", "name": "signup", "path": "/menu"})

        assert response.status_code == 422
        assert "cannot be set on an event of type 'event'" in response.text

    def test_an_address_has_to_be_one(self, client, token, website):
        response = send(client, token, {
            "type": "event", "name": "signup", "ip": "not-an-address", "user_agent": PERSON,
        })

        assert response.status_code == 422
        assert "IPv4 or IPv6" in response.text
