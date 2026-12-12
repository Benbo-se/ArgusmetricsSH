"""Blocking rules per website (#221).

What is checked here is what the application decides: what a rule may say,
which requests it matches, that a matching request stores nothing and is
counted against the rule, and who may write the list.

The development database connects as the table owner, where row-level
security never applies, so nothing here proves a policy. Those tests are in
test_tenant_isolation.py (TestBlockRules), which runs as an unprivileged role.
"""
import pytest
from sqlalchemy import text

from app.services import block_rules
from app.services.analytics_recording_service import AnalyticsRecordingService
from app.services.block_rules import matching_rule, normalise
from app.services.website_lookup import resolve_tracking_code
from tests.test_annotations import _member, _stranger, acting_as

API = "/api/v1/block-rules"
BROWSER = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Firefox/130.0"}


def _rule(db, website, kind, value):
    rule_id = db.execute(
        text(
            "INSERT INTO block_rules (website_id, kind, value) "
            "VALUES (:w, :k, :v) RETURNING id"
        ),
        {"w": website["id"], "k": kind, "v": value},
    ).scalar()
    db.commit()
    return rule_id


def _hits(db, rule_id):
    return db.execute(
        text("SELECT hits, last_hit_at FROM block_rules WHERE id = :i"), {"i": rule_id}
    ).one()


def _pageviews(db, website):
    return db.execute(
        text("SELECT count(*) FROM pageviews WHERE website_id = :w"), {"w": website["id"]}
    ).scalar()


@pytest.fixture
def from_address(monkeypatch):
    def _set(address):
        monkeypatch.setattr(
            "app.routers.analytics.get_client_ip", lambda request: address
        )

    return _set


@pytest.fixture
def in_country(monkeypatch):
    def _set(code):
        monkeypatch.setattr(
            AnalyticsRecordingService, "_get_country_from_ip", lambda self, ip: code
        )

    return _set


def _track(client, website, path="/", **extra):
    headers = dict(BROWSER)
    headers.update(extra.pop("headers", {}))
    return client.post(
        "/api/v1/analytics/track",
        json={"tracking_code": website["tracking_code"], "path": path, **extra},
        headers=headers,
    )


# --- what a rule may say -----------------------------------------------------


@pytest.mark.parametrize("kind, typed, stored", [
    ("ip", " 203.0.113.7 ", "203.0.113.7"),
    ("ip", "203.0.113.7/32", "203.0.113.7"),
    ("ip", "203.0.113.77/24", "203.0.113.0/24"),
    ("ip", "2001:DB8::1", "2001:db8::1"),
    ("ip", "2001:db8:1234::/48", "2001:db8:1234::/48"),
    ("country", "se", "SE"),
    ("path", "/admin/", "/admin"),
    ("path", "/admin/**", "/admin/*"),
    ("referrer", "https://www.Spam.example/path?x=1", "spam.example"),
    ("referrer", "spam.example:8080", "spam.example"),
    ("hostname", "Staging.Example.com.", "staging.example.com"),
    ("hostname", "https://staging.example.com/", "staging.example.com"),
])
def test_a_value_is_stored_one_way(kind, typed, stored):
    assert normalise(kind, typed) == stored


@pytest.mark.parametrize("kind, typed", [
    ("ip", "not an address"),
    ("ip", "203.0.113"),
    ("ip", "0.0.0.0/0"),
    ("ip", "10.0.0.0/7"),
    ("ip", "::/0"),
    ("country", "Sweden"),
    ("country", "ZZ"),
    ("path", "admin"),
    ("path", "/admin?x=1"),
    ("referrer", "not a host!"),
    ("hostname", ""),
    ("visitor", "anything"),
])
def test_what_is_not_a_rule_is_refused_with_a_sentence(kind, typed):
    with pytest.raises(ValueError) as refused:
        normalise(kind, typed)
    assert len(str(refused.value)) > 10


# --- which requests a rule matches --------------------------------------------


@pytest.mark.parametrize("rule, request_, matches", [
    (("ip", "203.0.113.7"), {"ip": "203.0.113.7"}, True),
    (("ip", "203.0.113.7"), {"ip": "203.0.113.8"}, False),
    (("ip", "203.0.113.0/24"), {"ip": "203.0.113.200"}, True),
    (("ip", "203.0.113.0/24"), {"ip": "203.0.114.1"}, False),
    (("ip", "2001:db8:1234::/48"), {"ip": "2001:db8:1234:5::9"}, True),
    (("ip", "2001:db8:1234::/48"), {"ip": "203.0.113.7"}, False),
    (("ip", "203.0.113.0/24"), {"ip": "2001:db8::1"}, False),
    (("ip", "203.0.113.7"), {"ip": "unknown"}, False),
    (("ip", "203.0.113.7"), {"ip": ""}, False),
    (("country", "SE"), {"country": lambda: "SE"}, True),
    (("country", "SE"), {"country": lambda: "NO"}, False),
    (("country", "SE"), {"country": lambda: None}, False),
    (("country", "SE"), {}, False),
    (("path", "/admin/*"), {"path": "/admin/users"}, True),
    (("path", "/admin/*"), {"path": "/admin/users/7?tab=2"}, True),
    (("path", "/admin/*"), {"path": "/administrator"}, False),
    (("path", "/admin"), {"path": "/admin/"}, True),
    (("path", "/admin"), {"path": "/admin/users"}, False),
    (("path", "/50%_off"), {"path": "/50xyoff"}, False),
    (("path", "/a.b"), {"path": "/aXb"}, False),
    (("path", "/admin/*"), {}, False),
    (("referrer", "spam.example"), {"referrer": "https://spam.example/x"}, True),
    (("referrer", "spam.example"), {"referrer": "http://www.spam.example"}, True),
    (("referrer", "spam.example"), {"referrer": "https://a.b.spam.example/"}, True),
    (("referrer", "spam.example"), {"referrer": "https://notspam.example/"}, False),
    (("referrer", "spam.example"), {"referrer": "https://spam.example.org/"}, False),
    (("referrer", "spam.example"), {"referrer": None}, False),
    (("hostname", "staging.example.com"), {"hostname": "Staging.example.com"}, True),
    (("hostname", "example.com"), {"hostname": "staging.example.com"}, False),
    (("hostname", "staging.example.com"), {}, False),
])
def test_which_requests_a_rule_matches(rule, request_, matches):
    found = matching_rule([(1, *rule)], **request_)
    assert (found is not None) is matches


def test_the_country_is_looked_up_once_and_only_for_a_country_rule():
    asked = []

    def country():
        asked.append(1)
        return "NO"

    matching_rule([(1, "ip", "203.0.113.7"), (2, "path", "/x")], ip="198.51.100.1",
                  path="/", country=country)
    assert asked == [], "a website with no country rule paid for a country lookup"

    matching_rule([(1, "country", "SE"), (2, "country", "DK")], country=country)
    assert asked == [1]


def test_a_rule_nobody_can_read_costs_no_visit():
    rules = [(1, "ip", "not-a-network"), (2, "mystery", "x"), (3, "country", "SE")]
    assert matching_rule(rules, ip="203.0.113.7", country=lambda: "SE") == (3, "country", "SE")


# --- recording -----------------------------------------------------------------


def test_the_rules_arrive_with_the_website(db, website, second_website):
    mine = _rule(db, website, "country", "SE")
    _rule(db, second_website, "country", "NO")
    resolved = resolve_tracking_code(db, website["tracking_code"])
    assert resolved.block_rules == ((mine, "country", "SE"),)


def test_a_website_without_rules_resolves_to_none(db, website):
    assert resolve_tracking_code(db, website["tracking_code"]).block_rules == ()


def test_a_blocked_address_stores_nothing_and_is_counted(client, db, website, from_address):
    rule = _rule(db, website, "ip", "203.0.113.0/24")
    from_address("203.0.113.9")
    response = _track(client, website)
    assert response.status_code == 200, response.text
    assert response.json()["message"] == "Tracking skipped (Blocked)"
    assert _pageviews(db, website) == 0
    hits, last = _hits(db, rule)
    assert hits == 1 and last is not None

    from_address("198.51.100.4")
    assert _track(client, website).json()["message"] == "Pageview recorded"
    assert _pageviews(db, website) == 1
    assert _hits(db, rule).hits == 1


@pytest.mark.parametrize("kind, value, request_", [
    ("country", "SE", {}),
    ("path", "/admin/*", {"path": "/admin/users"}),
    ("referrer", "spam.example", {"referrer": "https://www.spam.example/win"}),
    ("hostname", "staging.example.com", {"hostname": "staging.example.com"}),
    ("hostname", "staging.example.com",
     {"headers": {"Origin": "https://staging.example.com"}}),
])
def test_each_kind_of_rule_blocks_a_pageview(
    client, db, website, in_country, kind, value, request_
):
    in_country("SE")
    rule = _rule(db, website, kind, value)
    response = _track(client, website, **dict(request_))
    assert response.status_code == 200, response.text
    assert _pageviews(db, website) == 0, f"a {kind} rule let the pageview through"
    assert _hits(db, rule).hits == 1


def test_a_blocked_pageview_reaches_no_goal_and_no_usage(client, db, website, from_address):
    _rule(db, website, "ip", "203.0.113.9")
    goal = db.execute(
        text(
            "INSERT INTO goals (website_id, name, path_pattern, created_at)"
            " VALUES (:w, 'Thanks', '/thanks', now()) RETURNING id"
        ),
        {"w": website["id"]},
    ).scalar()
    db.commit()
    from_address("203.0.113.9")
    assert _track(client, website, path="/thanks").status_code == 200
    assert db.execute(
        text("SELECT count(*) FROM goal_conversions WHERE goal_id = :g"), {"g": goal}
    ).scalar() == 0


def test_another_websites_rule_blocks_nothing_here(client, db, website, second_website, from_address):
    theirs = _rule(db, second_website, "ip", "203.0.113.9")
    from_address("203.0.113.9")
    assert _track(client, website).json()["message"] == "Pageview recorded"
    assert _pageviews(db, website) == 1
    assert _hits(db, theirs).hits == 0


def test_a_blocked_address_sends_no_event_either(client, db, website, from_address):
    rule = _rule(db, website, "ip", "203.0.113.9")
    from_address("203.0.113.9")
    response = client.post(
        "/api/v1/analytics/track-event",
        json={"tracking_code": website["tracking_code"], "event_name": "signup"},
        headers=BROWSER,
    )
    assert response.status_code == 200, response.text
    assert response.json()["message"] == "Tracking skipped (Blocked)"
    assert db.execute(
        text("SELECT count(*) FROM custom_events WHERE website_id = :w"), {"w": website["id"]}
    ).scalar() == 0
    assert _hits(db, rule).hits == 1


def test_an_event_from_a_blocked_hostname_is_left_out(client, db, website):
    _rule(db, website, "hostname", "staging.example.com")
    for origin, kept in (("https://staging.example.com", 0), ("https://example.com", 1)):
        response = client.post(
            "/api/v1/analytics/track-event",
            json={"tracking_code": website["tracking_code"], "event_name": "signup"},
            headers={**BROWSER, "Origin": origin},
        )
        assert response.status_code == 200, response.text
        assert db.execute(
            text("SELECT count(*) FROM custom_events WHERE website_id = :w"),
            {"w": website["id"]},
        ).scalar() == kept


def test_a_page_rule_says_nothing_about_an_event(client, db, website):
    _rule(db, website, "path", "/*")
    response = client.post(
        "/api/v1/analytics/track-event",
        json={"tracking_code": website["tracking_code"], "event_name": "signup"},
        headers=BROWSER,
    )
    assert response.status_code == 200, response.text
    assert "custom event" in response.json()["message"]


# --- the list --------------------------------------------------------------------


class TestTheList:
    def test_the_owner_adds_a_rule_and_it_is_stored_normalised(self, owner_client, db, website):
        r = owner_client.post(
            f"{API}?website_id={website['id']}", json={"kind": "ip", "value": "203.0.113.77/24"}
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert (body["kind"], body["value"], body["hits"]) == ("ip", "203.0.113.0/24", 0)
        assert db.execute(
            text("SELECT value FROM block_rules WHERE id = :i"), {"i": body["id"]}
        ).scalar() == "203.0.113.0/24"

    def test_a_country_is_listed_with_its_name(self, owner_client, website):
        owner_client.post(f"{API}?website_id={website['id']}", json={"kind": "country", "value": "se"})
        listed = owner_client.get(f"{API}?website_id={website['id']}").json()
        assert [rule["label"] for rule in listed] == ["Sweden (SE)"]

    def test_the_list_says_what_a_rule_has_turned_away(
        self, owner_client, client, db, website, from_address
    ):
        _rule(db, website, "ip", "203.0.113.9")
        from_address("203.0.113.9")
        _track(client, website)
        _track(client, website)
        listed = owner_client.get(f"{API}?website_id={website['id']}").json()
        assert listed[0]["hits"] == 2 and listed[0]["last_hit_at"]

    def test_a_refused_value_comes_back_as_a_sentence(self, owner_client, website):
        r = owner_client.post(
            f"{API}?website_id={website['id']}", json={"kind": "ip", "value": "0.0.0.0/0"}
        )
        assert r.status_code == 422, r.text
        assert "too wide" in r.json()["details"][0]["msg"]

    def test_the_same_rule_twice_is_refused(self, owner_client, website):
        body = {"kind": "referrer", "value": "spam.example"}
        assert owner_client.post(f"{API}?website_id={website['id']}", json=body).status_code == 201
        again = owner_client.post(
            f"{API}?website_id={website['id']}",
            json={"kind": "referrer", "value": "https://www.spam.example/"},
        )
        assert again.status_code == 409, again.text

    def test_a_website_holds_only_so_many(self, owner_client, db, website, monkeypatch):
        monkeypatch.setattr(block_rules, "MAX_PER_WEBSITE", 1)
        _rule(db, website, "country", "SE")
        r = owner_client.post(
            f"{API}?website_id={website['id']}", json={"kind": "country", "value": "NO"}
        )
        assert r.status_code == 400, r.text

    def test_a_rule_is_deleted_and_stops_blocking(
        self, owner_client, client, db, website, from_address
    ):
        rule = _rule(db, website, "ip", "203.0.113.9")
        r = owner_client.delete(f"{API}/{rule}?website_id={website['id']}")
        assert r.status_code == 200, r.text
        from_address("203.0.113.9")
        assert _track(client, website).json()["message"] == "Pageview recorded"

    def test_a_rule_on_another_website_is_not_found(self, owner_client, db, website, second_website):
        theirs = _rule(db, second_website, "country", "SE")
        r = owner_client.delete(f"{API}/{theirs}?website_id={website['id']}")
        assert r.status_code == 404, r.text
        assert db.execute(
            text("SELECT count(*) FROM block_rules WHERE id = :i"), {"i": theirs}
        ).scalar() == 1

    def test_a_viewer_reads_and_cannot_write(self, client, db, website):
        rule = _rule(db, website, "country", "SE")
        viewer = _member(db, website, "viewer")
        with acting_as(db, viewer):
            assert len(client.get(f"{API}?website_id={website['id']}").json()) == 1
            assert client.post(
                f"{API}?website_id={website['id']}", json={"kind": "country", "value": "NO"}
            ).status_code in (403, 404)
            assert client.delete(
                f"{API}/{rule}?website_id={website['id']}"
            ).status_code in (403, 404)
        assert db.execute(text("SELECT count(*) FROM block_rules")).scalar() == 1

    def test_an_admin_writes(self, client, db, website):
        admin = _member(db, website, "admin")
        with acting_as(db, admin):
            r = client.post(
                f"{API}?website_id={website['id']}", json={"kind": "country", "value": "NO"}
            )
        assert r.status_code == 201, r.text

    def test_a_stranger_sees_no_such_website(self, client, db, website):
        _rule(db, website, "country", "SE")
        with acting_as(db, _stranger(db)):
            assert client.get(f"{API}?website_id={website['id']}").status_code == 404
            assert client.post(
                f"{API}?website_id={website['id']}", json={"kind": "country", "value": "NO"}
            ).status_code == 404

    def test_without_a_session_there_is_nothing(self, client, website):
        assert client.get(f"{API}?website_id={website['id']}").status_code == 401


def test_the_settings_page_offers_the_section_and_the_visitors_own_address(
    owner_client, website
):
    body = owner_client.get(f"/dashboard/website/{website['id']}/settings").text
    assert 'id="blocking"' in body and 'href="#blocking"' in body
    assert 'data-own-address="testclient"' in body, "the page does not say where its reader is"
