"""Alerts for the other anomalies (#217): opt-in, once a day per kind, and a
country detector that no longer cries wolf about the site's own country."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.database import set_rls_context
from app.services.alert_service import AlertService
from app.services.anomaly_detection_service import AnomalyDetectionService
from tests.test_alert_drop_webhook import _enable, mail, posted  # noqa: F401 (fixtures)


def _views(db, website, count, country, minutes_ago=5, days_ago=0, visitor=None, referrer=None):
    db.execute(
        text("INSERT INTO pageviews (website_id, path, visitor_hash, timestamp, country, referrer) "
             "SELECT :w, '/', coalesce(:v, md5(random()::text || g::text)), "
             "now() - make_interval(days => :d, mins => :m), :c, :r FROM generate_series(1, :n) g"),
        {"w": website["id"], "n": count, "c": country, "m": minutes_ago, "d": days_ago,
         "v": visitor, "r": referrer},
    )


def _minutes_into_hour():
    return datetime.now(timezone.utc).minute


class TestARareCountry:
    def test_the_sites_own_country_is_not_an_anomaly(self, db, website):
        set_rls_context(db, context="job")
        _views(db, website, 300, "SE", days_ago=2)
        _views(db, website, 30, "SE", minutes_ago=0)
        db.commit()

        assert AnomalyDetectionService(db).detect_geographic_anomaly(website["id"]) is None

    def test_a_country_that_is_rarely_here_is(self, db, website):
        set_rls_context(db, context="job")
        _views(db, website, 300, "SE", days_ago=2)
        _views(db, website, 2, "VN", days_ago=2)
        _views(db, website, 25, "VN", minutes_ago=0)
        db.commit()

        found = AnomalyDetectionService(db).detect_geographic_anomaly(website["id"])

        assert found["country"] == "VN" and found["usual_percentage"] < 5


class TestTheAlert:
    def _spam(self, db, website):
        _views(db, website, 12, "SE", minutes_ago=0, referrer="https://semalt.example/")
        db.commit()

    def test_off_by_default_says_nothing(self, db, website):
        set_rls_context(db, context="job")
        _enable(db, website)
        self._spam(db, website)

        assert AlertService(db).check_anomalies(website["id"]) == []

    def test_on_it_reports_once_a_day_per_kind(self, db, website, mail, posted):
        set_rls_context(db, context="job")
        _enable(db, website, anomaly_enabled=True, webhook_url="https://hooks.example.com/a")
        self._spam(db, website)
        service = AlertService(db)

        [anomaly] = service.check_anomalies(website["id"])
        assert anomaly["type"] == "referrer_spam"
        assert service.send_anomaly_alert(website["id"], anomaly, website["email"], "Shop")

        assert "Referrer spam" in mail[0][1]
        assert posted[0][1]["event"] == "anomaly_referrer_spam"
        assert posted[0][1]["text"].startswith("Shop: Referrer spam detected")
        assert service.check_anomalies(website["id"]) == [], "reported twice in a day"

    def test_the_switch_is_saved_and_left_alone(self, owner_client, website):
        url = f"/api/v1/analytics/alerts/{website['id']}"
        on = owner_client.put(url, json={"spike_threshold": 2.0, "email_enabled": True, "anomaly_enabled": True})
        assert on.json()["anomaly_enabled"] is True
        older = owner_client.put(url, json={"spike_threshold": 2.0, "email_enabled": True})
        assert older.json()["anomaly_enabled"] is True
