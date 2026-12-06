"""Alerts when traffic stops, and alerts to a webhook (#217).

The webhook is a request this server makes to an address somebody typed, so
most of what is checked about it is where it will not go.
"""
import pytest
from sqlalchemy import text

from app.database import set_rls_context
from app.services import webhook_service
from app.services.alert_service import AlertService
from app.services.webhook_service import WebhookRefused, normalise_url
from tests.test_annotations import _member, acting_as

API = "/api/v1/analytics/alerts"
PUBLIC = "8.8.8.8"


def _enable(db, website, **columns):
    values = {"website_id": website["id"], "spike_threshold": 2.0, "email_enabled": True,
              "alert_email": website["email"], **columns}
    names = list(values)
    db.execute(
        text(
            f"INSERT INTO alert_settings ({', '.join(names)}) "
            f"VALUES ({', '.join(':' + n for n in names)})"
        ),
        values,
    )


def _views(db, website, count, days_ago=0, minutes_ago=30):
    db.execute(
        text(
            "INSERT INTO pageviews (website_id, path, visitor_hash, timestamp) "
            "SELECT :w, '/', md5(random()::text || g::text), "
            "       now() - make_interval(days => :d, mins => :m) "
            "  FROM generate_series(1, :n) g"
        ),
        {"w": website["id"], "d": days_ago, "m": minutes_ago, "n": count},
    )


def _a_week_of(db, website, per_day, skip=()):
    for day in range(1, 8):
        if day not in skip:
            _views(db, website, per_day, days_ago=day)


def _stored(db, website, column):
    return db.execute(
        text(f"SELECT {column} FROM alert_settings WHERE website_id = :w"), {"w": website["id"]}
    ).scalar()


@pytest.fixture
def mail(monkeypatch):
    """A mail backend that records what it sends."""
    from app.services.email_service import email_service

    sent = []
    monkeypatch.setattr(email_service, "smtp_configured", True)
    monkeypatch.setattr(email_service, "configured", True)
    monkeypatch.setattr(
        email_service, "_deliver",
        lambda to, subject, text, html: sent.append((to, subject, text, html)) or True,
    )
    monkeypatch.setattr(email_service, "_log_email", lambda *a, **k: None)
    return sent


@pytest.fixture
def no_mail(monkeypatch):
    from app.services.email_service import email_service

    monkeypatch.setattr(email_service, "configured", False)
    monkeypatch.setattr(email_service, "smtp_configured", False)
    monkeypatch.setattr(email_service, "lettermint_configured", False)


@pytest.fixture
def posted(monkeypatch):
    """Webhook posts, recorded instead of sent. Set .answer to change what
    the address says."""
    class Posts(list):
        answer = (True, "Delivered. The address answered 200.")

    posts = Posts()

    def post_json(url, payload):
        posts.append((url, payload))
        return posts.answer

    monkeypatch.setattr(webhook_service, "post_json", post_json)
    return posts


# --- a silent hour -------------------------------------------------------------


class TestASilentHour:
    def test_no_views_in_an_hour_that_always_has_some_is_a_drop(self, db, website):
        set_rls_context(db, context="job")
        _enable(db, website)
        _a_week_of(db, website, 10)
        db.commit()

        drop = AlertService(db).check_traffic_drop(website["id"])

        assert drop is not None and drop["typical_hourly"] == 10

    def test_one_view_is_not_silence(self, db, website):
        set_rls_context(db, context="job")
        _enable(db, website)
        _a_week_of(db, website, 10)
        _views(db, website, 1)
        db.commit()

        assert AlertService(db).check_traffic_drop(website["id"]) is None

    def test_an_hour_that_is_sometimes_empty_is_not_reported(self, db, website):
        set_rls_context(db, context="job")
        _enable(db, website)
        _a_week_of(db, website, 20, skip=(3,))
        db.commit()

        assert AlertService(db).check_traffic_drop(website["id"]) is None

    def test_a_quiet_site_is_not_reported(self, db, website):
        set_rls_context(db, context="job")
        _enable(db, website)
        _a_week_of(db, website, 2)
        db.commit()

        assert AlertService(db).check_traffic_drop(website["id"]) is None

    def test_views_from_hosting_providers_do_not_break_the_silence(self, db, website):
        set_rls_context(db, context="job")
        _enable(db, website)
        _a_week_of(db, website, 10)
        db.execute(
            text(
                "INSERT INTO pageviews (website_id, path, visitor_hash, timestamp, traffic_class) "
                "VALUES (:w, '/', 'crawler', now() - interval '10 minutes', 'datacenter')"
            ),
            {"w": website["id"]},
        )
        db.commit()

        assert AlertService(db).check_traffic_drop(website["id"]) is not None

    @pytest.mark.parametrize("columns", [
        {"drop_enabled": False},
        {"email_enabled": False},
    ])
    def test_switched_off_it_says_nothing(self, db, website, columns):
        set_rls_context(db, context="job")
        _enable(db, website, **columns)
        _a_week_of(db, website, 10)
        db.commit()

        assert AlertService(db).check_traffic_drop(website["id"]) is None

    def test_without_settings_it_says_nothing(self, db, website):
        set_rls_context(db, context="job")
        _a_week_of(db, website, 10)
        db.commit()

        assert AlertService(db).check_traffic_drop(website["id"]) is None

    def test_it_is_reported_once_a_day_and_apart_from_the_spike(self, db, website, mail):
        set_rls_context(db, context="job")
        _enable(db, website)
        _a_week_of(db, website, 10)
        db.commit()
        service = AlertService(db)

        drop = service.check_traffic_drop(website["id"])
        assert service.send_drop_alert(website["id"], drop, website["email"], "Site")
        assert service.check_traffic_drop(website["id"]) is None, "reported again straight away"
        assert _stored(db, website, "last_alerted_at") is None, (
            "a silent hour started the spike's cooldown"
        )

        db.execute(
            text("UPDATE alert_settings SET last_drop_alerted_at = now() - interval '25 hours' "
                 "WHERE website_id = :w"),
            {"w": website["id"]},
        )
        db.commit()
        assert service.check_traffic_drop(website["id"]) is not None, "the cooldown never ends"

    def test_the_mail_says_what_happened_and_where_to_look(self, db, website, mail):
        set_rls_context(db, context="job")
        _enable(db, website)
        db.commit()
        drop = {"website_id": website["id"], "current_hour_views": 0, "typical_hourly": 12.4}

        assert AlertService(db).send_drop_alert(website["id"], drop, website["email"], "A <b>Site</b>")

        to, subject, plain, html = mail[0]
        assert to == website["email"]
        assert "No traffic in the last hour" in subject
        assert "usually has about 12" in plain
        assert "/settings#installation" in html
        assert "<b>Site</b>" not in html, "the website's name went into the mail as markup"


# --- delivery --------------------------------------------------------------------


class TestDelivery:
    SPIKE = {"current_hour_views": 100, "typical_hourly": 20, "threshold": 2.0,
             "spike_percentage": 500.0}

    def test_an_alert_goes_to_the_mail_and_to_the_webhook(self, db, website, mail, posted):
        set_rls_context(db, context="job")
        _enable(db, website, webhook_url="https://hooks.example.com/x")
        db.commit()

        assert AlertService(db).send_spike_alert(website["id"], self.SPIKE, website["email"], "Site")

        assert len(mail) == 1
        url, payload = posted[0]
        assert url == "https://hooks.example.com/x"
        assert payload["event"] == "traffic_spike"
        assert payload["text"].startswith("Site is at 5.0 times its usual traffic")
        assert payload["website"] == {"id": website["id"], "name": "Site"}
        assert payload["current_hour_views"] == 100 and payload["typical_hourly"] == 20
        assert payload["url"].endswith(f"/dashboard/website/{website['id']}")

    def test_a_webhook_alone_is_a_delivered_alert(self, db, website, no_mail, posted):
        """An instance with no mail backend, which is most self-hosted ones on
        their first day, can still be told."""
        set_rls_context(db, context="job")
        _enable(db, website, webhook_url="https://hooks.example.com/x")
        db.commit()

        assert AlertService(db).send_spike_alert(website["id"], self.SPIKE, website["email"], "Site")
        assert _stored(db, website, "last_alerted_at") is not None

    def test_a_webhook_that_refuses_starts_no_cooldown(self, db, website, no_mail, posted):
        posted.answer = (False, "The address answered 500")
        set_rls_context(db, context="job")
        _enable(db, website, webhook_url="https://hooks.example.com/x")
        db.commit()

        assert AlertService(db).send_spike_alert(
            website["id"], self.SPIKE, website["email"], "Site"
        ) is False
        assert _stored(db, website, "last_alerted_at") is None

    def test_a_dead_webhook_does_not_stop_the_mail(self, db, website, mail, posted):
        posted.answer = (False, "The address did not answer within five seconds")
        set_rls_context(db, context="job")
        _enable(db, website, webhook_url="https://hooks.example.com/x")
        db.commit()

        assert AlertService(db).send_spike_alert(website["id"], self.SPIKE, website["email"], "Site")
        assert len(mail) == 1

    def test_no_webhook_no_post(self, db, website, mail, posted):
        set_rls_context(db, context="job")
        _enable(db, website)
        db.commit()

        AlertService(db).send_spike_alert(website["id"], self.SPIKE, website["email"], "Site")

        assert posted == []

    def test_a_silent_hour_is_posted_too(self, db, website, no_mail, posted):
        set_rls_context(db, context="job")
        _enable(db, website, webhook_url="https://hooks.example.com/x")
        db.commit()
        drop = {"website_id": website["id"], "current_hour_views": 0, "typical_hourly": 12.4}

        assert AlertService(db).send_drop_alert(website["id"], drop, website["email"], "Site")

        payload = posted[0][1]
        assert payload["event"] == "traffic_drop"
        assert "recorded no pageviews in the last hour" in payload["text"]
        assert _stored(db, website, "last_drop_alerted_at") is not None


# --- where a webhook may point ------------------------------------------------


@pytest.mark.parametrize("typed, stored", [
    (" https://hooks.example.com/services/T0/B0/xyz ", "https://hooks.example.com/services/T0/B0/xyz"),
    ("https://example.com:8443/hook?token=abc", "https://example.com:8443/hook?token=abc"),
    ("https://example.com/hook#section", "https://example.com/hook"),
    (f"https://{PUBLIC}/hook", f"https://{PUBLIC}/hook"),
    ("HTTPS://Example.com/hook", "https://Example.com/hook"),
])
def test_an_address_is_stored(typed, stored):
    assert normalise_url(typed) == stored


@pytest.mark.parametrize("typed", [
    "",
    "hooks.example.com/x",
    "http://hooks.example.com/x",
    "ftp://hooks.example.com/x",
    "https://",
    "https://user:secret@hooks.example.com/x",
    "https://localhost/x",
    "https://intranet/x",
    "https://127.0.0.1/x",
    "https://10.0.0.5/x",
    "https://192.168.1.10/x",
    "https://169.254.169.254/latest/meta-data",
    "https://[::1]/x",
    "https://[fe80::1]/x",
    "https://[::ffff:10.0.0.5]/x",
    "https://hooks.example.com:notaport/x",
    "https://hooks.example.com/a b",
    "https://hooks.example.com/" + "x" * 500,
])
def test_an_address_is_refused_with_a_sentence(typed):
    with pytest.raises(WebhookRefused) as refused:
        normalise_url(typed)
    assert len(str(refused.value)) > 10


@pytest.mark.parametrize("address, public", [
    ("8.8.8.8", True),
    ("2606:4700:4700::1111", True),
    ("127.0.0.1", False),
    ("10.1.2.3", False),
    ("172.16.0.1", False),
    ("192.168.1.1", False),
    ("169.254.169.254", False),
    ("100.64.0.1", False),
    ("0.0.0.0", False),
    ("224.0.0.1", False),
    ("::1", False),
    ("fe80::1", False),
    ("fc00::1", False),
    ("::ffff:127.0.0.1", False),
    ("::ffff:192.168.1.1", False),
    ("not an address", False),
])
def test_which_addresses_are_the_public_internet(address, public):
    assert webhook_service._is_public(address) is public


class TestSending:
    """post_json with the network replaced: what it resolves, what it refuses
    to connect to, and what it makes of the answer."""

    @pytest.fixture
    def network(self, monkeypatch):
        class Network:
            resolves_to = [PUBLIC]
            status = 200
            connections = []
            requests = []

        net = Network()
        net.connections, net.requests = [], []

        def getaddrinfo(host, port, type=0):
            return [(2, 1, 6, "", (address, port)) for address in net.resolves_to]

        class Response:
            status = 200

            def read(self, n=None):
                return b"ok"

        class Connection:
            def __init__(self, host, port, address):
                net.connections.append((host, port, address))

            def request(self, method, target, body=None, headers=None):
                net.requests.append((method, target, body, headers))

            def getresponse(self):
                response = Response()
                response.status = net.status
                return response

            def close(self):
                pass

        monkeypatch.setattr(webhook_service.socket, "getaddrinfo", getaddrinfo)
        monkeypatch.setattr(webhook_service, "_PinnedConnection", Connection)
        return net

    def test_it_posts_json_to_the_address_it_checked(self, network):
        ok, detail = webhook_service.post_json(
            "https://hooks.example.com/services/x?k=1", {"text": "hello"}
        )

        assert ok, detail
        assert network.connections == [("hooks.example.com", 443, PUBLIC)]
        method, target, body, headers = network.requests[0]
        assert (method, target) == ("POST", "/services/x?k=1")
        assert body == b'{"text": "hello"}'
        assert headers["Content-Type"] == "application/json"

    @pytest.mark.parametrize("resolves_to", [
        ["127.0.0.1"],
        ["10.0.0.5"],
        ["192.168.1.10"],
        ["169.254.169.254"],
        ["::1"],
        [PUBLIC, "10.0.0.5"],
        [],
    ])
    def test_a_name_that_resolves_inside_is_never_connected_to(self, network, resolves_to):
        network.resolves_to = resolves_to

        ok, detail = webhook_service.post_json("https://hooks.example.com/x", {"text": "hello"})

        assert ok is False and "address" in detail
        assert network.connections == [], "a connection was opened to an address that was refused"

    @pytest.mark.parametrize("status, delivered", [
        (200, True), (204, True), (301, False), (302, False), (404, False), (500, False),
    ])
    def test_what_the_answer_means(self, network, status, delivered):
        network.status = status

        ok, detail = webhook_service.post_json("https://hooks.example.com/x", {"text": "hello"})

        assert ok is delivered
        assert str(status) in detail

    def test_an_address_that_does_not_answer_is_a_sentence_not_an_exception(self, monkeypatch, network):
        class Dead:
            def __init__(self, *a):
                pass

            def request(self, *a, **k):
                raise TimeoutError("timed out")

            def close(self):
                pass

        monkeypatch.setattr(webhook_service, "_PinnedConnection", Dead)

        ok, detail = webhook_service.post_json("https://hooks.example.com/x", {"text": "hello"})

        assert ok is False and "did not answer" in detail

    def test_a_refused_address_is_not_resolved(self, monkeypatch):
        def getaddrinfo(*a, **k):
            raise AssertionError("resolved an address that should have been refused unseen")

        monkeypatch.setattr(webhook_service.socket, "getaddrinfo", getaddrinfo)

        ok, detail = webhook_service.post_json("http://hooks.example.com/x", {})

        assert ok is False and "https://" in detail


# --- the settings ---------------------------------------------------------------


class TestTheSettings:
    def _save(self, client, website, **body):
        return client.put(
            f"{API}/{website['id']}",
            json={"spike_threshold": 2.0, "email_enabled": True, **body},
        )

    def test_a_webhook_and_the_drop_switch_are_saved(self, owner_client, db, website):
        r = self._save(owner_client, website, drop_enabled=False,
                       webhook_url=" https://hooks.example.com/x#top ")
        assert r.status_code == 200, r.text
        assert r.json()["webhook_url"] == "https://hooks.example.com/x"
        assert r.json()["drop_enabled"] is False
        assert _stored(db, website, "webhook_url") == "https://hooks.example.com/x"
        assert _stored(db, website, "drop_enabled") is False

    def test_an_empty_address_removes_the_webhook(self, owner_client, db, website):
        self._save(owner_client, website, webhook_url="https://hooks.example.com/x")
        r = self._save(owner_client, website, webhook_url="")
        assert r.status_code == 200, r.text
        assert _stored(db, website, "webhook_url") is None

    def test_a_client_that_does_not_mention_them_changes_neither(self, owner_client, db, website):
        self._save(owner_client, website, drop_enabled=False,
                   webhook_url="https://hooks.example.com/x")
        r = self._save(owner_client, website)
        assert r.status_code == 200, r.text
        assert _stored(db, website, "webhook_url") == "https://hooks.example.com/x"
        assert _stored(db, website, "drop_enabled") is False

    @pytest.mark.parametrize("url, says", [
        ("http://hooks.example.com/x", "https://"),
        ("https://192.168.1.10/x", "public internet"),
        ("https://localhost/x", "public internet"),
    ])
    def test_an_address_that_may_not_be_used_is_refused_in_words(
        self, owner_client, db, website, url, says
    ):
        r = self._save(owner_client, website, webhook_url=url)
        assert r.status_code == 422, r.text
        assert says in r.json()["details"][0]["msg"]
        assert _stored(db, website, "webhook_url") is None

    def test_the_whole_slider_saves(self, owner_client, db, website):
        """The page's slider goes to ten times and the API stopped at five."""
        r = owner_client.put(
            f"{API}/{website['id']}", json={"spike_threshold": 8.5, "email_enabled": True}
        )
        assert r.status_code == 200, r.text
        assert _stored(db, website, "spike_threshold") == 8.5

    def test_the_page_carries_what_is_stored(self, owner_client, db, website):
        self._save(owner_client, website, drop_enabled=False,
                   webhook_url="https://hooks.example.com/x")
        page = owner_client.get(f"/dashboard/website/{website['id']}/settings").text
        assert 'data-webhook="https://hooks.example.com/x"' in page
        assert 'data-drop="false"' in page
        assert 'id="alert-webhook"' in page and "data-webhook-test" in page

    def test_a_new_website_has_the_drop_alert_on(self, owner_client, website):
        page = owner_client.get(f"/dashboard/website/{website['id']}/settings").text
        assert 'data-drop="true"' in page and 'data-webhook=""' in page


class TestTheTestButton:
    def test_it_posts_a_test_and_says_what_the_address_answered(self, owner_client, website, posted):
        r = owner_client.post(
            f"{API}/{website['id']}/test-webhook", json={"webhook_url": "https://hooks.example.com/x"}
        )
        assert r.status_code == 200, r.text
        assert r.json() == {"delivered": True, "detail": "Delivered. The address answered 200."}
        url, payload = posted[0]
        assert url == "https://hooks.example.com/x" and payload["event"] == "test"
        assert "This is a test from Argusmetrics" in payload["text"]

    def test_an_address_that_refuses_is_reported_not_raised(self, owner_client, website, posted):
        posted.answer = (False, "The address answered 404")
        r = owner_client.post(
            f"{API}/{website['id']}/test-webhook", json={"webhook_url": "https://hooks.example.com/x"}
        )
        assert r.status_code == 200, r.text
        assert r.json() == {"delivered": False, "detail": "The address answered 404"}

    def test_an_inside_address_is_refused_before_anything_is_sent(self, owner_client, website, posted):
        r = owner_client.post(
            f"{API}/{website['id']}/test-webhook", json={"webhook_url": "https://10.0.0.5/x"}
        )
        assert r.status_code == 422, r.text
        assert posted == []

    def test_a_viewer_cannot_make_the_server_send(self, client, db, website, posted):
        viewer = _member(db, website, "viewer")
        with acting_as(db, viewer):
            r = client.post(
                f"{API}/{website['id']}/test-webhook",
                json={"webhook_url": "https://hooks.example.com/x"},
            )
        assert r.status_code == 403, r.text
        assert posted == []

    def test_there_is_a_limit_to_how_many(self, owner_client, website, posted):
        answers = [
            owner_client.post(
                f"{API}/{website['id']}/test-webhook",
                json={"webhook_url": "https://hooks.example.com/x"},
            ).status_code
            for _ in range(7)
        ]
        assert answers[:5] == [200] * 5 and 429 in answers[5:]
        assert len(posted) == 5
