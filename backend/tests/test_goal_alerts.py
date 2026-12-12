"""Alerts on goals (#217): a daily target reached, and a goal that stops.

The traffic can look normal while the checkout is broken. These read what
the hourly job would find, what it sends, and that each goal keeps its own
once-a-day limit.
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.database import set_rls_context
from app.models.website import Website
from app.services.alert_service import AlertService
from tests.test_alert_drop_webhook import _enable, mail, posted  # noqa: F401 (fixtures)


def _goal(db, website, name="Order placed", event="order_placed", **columns):
    values = {"w": website["id"], "n": name, "e": event, **columns}
    extra = "".join(f", {c}" for c in columns)
    marks = "".join(f", :{c}" for c in columns)
    return db.execute(
        text(f"INSERT INTO goals (website_id, name, event_name, created_at{extra}) "
             f"VALUES (:w, :n, :e, now() - interval '30 days'{marks}) RETURNING id"),
        values,
    ).scalar()


def _converts(db, website, goal_id, count, hours_ago):
    db.execute(
        text(
            "INSERT INTO goal_conversions (goal_id, website_id, visitor_hash, timestamp) "
            "SELECT :g, :w, md5(random()::text || n::text), now() - make_interval(hours => :h) "
            "  FROM generate_series(1, :c) n"
        ),
        {"g": goal_id, "w": website["id"], "c": count, "h": hours_ago},
    )


def _a_week_of(db, website, goal_id, per_day, skip=()):
    """Conversions in the middle of each of the seven 24-hour stretches
    before the last one."""
    for day in range(1, 8):
        if day not in skip:
            _converts(db, website, goal_id, per_day, hours_ago=24 * day + 12)


def _site(db, website):
    return db.query(Website).filter(Website.id == website["id"]).one()


def _column(db, goal_id, column):
    return db.execute(text(f"SELECT {column} FROM goals WHERE id = :g"), {"g": goal_id}).scalar()


# --- a goal that stops ---------------------------------------------------------


class TestAGoalThatStops:
    def test_a_day_without_conversions_where_every_day_has_some(self, db, website):
        set_rls_context(db, context="job")
        _enable(db, website)
        goal = _goal(db, website)
        _a_week_of(db, website, goal, 6)
        db.commit()

        quiet = AlertService(db).check_quiet_goals(website["id"])

        assert [(g.id, usual) for g, usual in quiet] == [(goal, 6.0)]

    def test_one_conversion_is_not_quiet(self, db, website):
        set_rls_context(db, context="job")
        _enable(db, website)
        goal = _goal(db, website)
        _a_week_of(db, website, goal, 6)
        _converts(db, website, goal, 1, hours_ago=20)
        db.commit()

        assert AlertService(db).check_quiet_goals(website["id"]) == []

    def test_a_goal_that_skips_days_is_not_reported(self, db, website):
        set_rls_context(db, context="job")
        _enable(db, website)
        goal = _goal(db, website)
        _a_week_of(db, website, goal, 10, skip=(4,))
        db.commit()

        assert AlertService(db).check_quiet_goals(website["id"]) == []

    def test_a_goal_with_few_conversions_is_not_reported(self, db, website):
        set_rls_context(db, context="job")
        _enable(db, website)
        goal = _goal(db, website)
        _a_week_of(db, website, goal, 1)
        db.commit()

        assert AlertService(db).check_quiet_goals(website["id"]) == []

    @pytest.mark.parametrize("columns", [{"goal_quiet_enabled": False}, {"email_enabled": False}])
    def test_switched_off_it_says_nothing(self, db, website, columns):
        set_rls_context(db, context="job")
        _enable(db, website, **columns)
        goal = _goal(db, website)
        _a_week_of(db, website, goal, 6)
        db.commit()

        assert AlertService(db).check_quiet_goals(website["id"]) == []

    def test_only_the_goal_that_stopped(self, db, website):
        set_rls_context(db, context="job")
        _enable(db, website)
        stopped = _goal(db, website)
        going = _goal(db, website, name="Signup", event="signup")
        _a_week_of(db, website, stopped, 6)
        _a_week_of(db, website, going, 6)
        _converts(db, website, going, 3, hours_ago=2)
        db.commit()

        quiet = AlertService(db).check_quiet_goals(website["id"])

        assert [g.id for g, _ in quiet] == [stopped]

    def test_reported_once_a_day_with_its_own_cooldown(self, db, website, mail, posted):
        set_rls_context(db, context="job")
        _enable(db, website, webhook_url="https://hooks.example.com/a")
        goal = _goal(db, website)
        _a_week_of(db, website, goal, 6)
        db.commit()
        service = AlertService(db)

        [(found, usual)] = service.check_quiet_goals(website["id"])
        assert service.send_goal_quiet_alert(found, usual, website["email"], "Shop")

        assert service.check_quiet_goals(website["id"]) == [], "reported again straight away"
        assert db.execute(
            text("SELECT last_drop_alerted_at FROM alert_settings WHERE website_id = :w"),
            {"w": website["id"]},
        ).scalar() is None, "a quiet goal started the silent hour's cooldown"

        to, subject, body, _ = mail[0]
        assert to == website["email"]
        assert "Order placed" in subject
        assert "no conversions in the last 24 hours" in body
        url, payload = posted[0]
        assert payload["event"] == "goal_quiet"
        assert payload["goal"] == {"id": goal, "name": "Order placed"}
        assert payload["typical_daily"] == 6.0
        assert payload["text"].startswith("Order placed on Shop has had no conversions")

        db.execute(text("UPDATE goals SET quiet_alerted_at = now() - interval '25 hours' WHERE id = :g"),
                   {"g": goal})
        db.commit()
        assert service.check_quiet_goals(website["id"]) != [], "the cooldown never ends"


# --- a daily target ------------------------------------------------------------


class TestADailyTarget:
    def test_a_target_reached_today(self, db, website):
        set_rls_context(db, context="job")
        goal = _goal(db, website, daily_target=5)
        _converts(db, website, goal, 6, hours_ago=0)
        db.commit()

        found = AlertService(db).check_goal_targets(_site(db, website))

        assert [(g.id, count) for g, count in found] == [(goal, 6)]

    def test_short_of_the_target_says_nothing(self, db, website):
        set_rls_context(db, context="job")
        goal = _goal(db, website, daily_target=5)
        _converts(db, website, goal, 4, hours_ago=0)
        db.commit()

        assert AlertService(db).check_goal_targets(_site(db, website)) == []

    def test_yesterday_does_not_count_toward_today(self, db, website):
        set_rls_context(db, context="job")
        db.execute(text("UPDATE websites SET timezone = 'UTC' WHERE id = :w"), {"w": website["id"]})
        goal = _goal(db, website, daily_target=5)
        hours_into_today = datetime.now(timezone.utc).hour
        _converts(db, website, goal, 9, hours_ago=hours_into_today + 2)
        db.commit()

        assert AlertService(db).check_goal_targets(_site(db, website)) == []

    def test_a_goal_without_a_target_says_nothing(self, db, website):
        set_rls_context(db, context="job")
        goal = _goal(db, website)
        _converts(db, website, goal, 50, hours_ago=0)
        db.commit()

        assert AlertService(db).check_goal_targets(_site(db, website)) == []

    def test_needs_no_alert_settings_and_goes_once_a_day(self, db, website, mail):
        """The target was asked for on the goal: it does not wait for the
        traffic-alert switch, and it goes once a day."""
        set_rls_context(db, context="job")
        goal = _goal(db, website, daily_target=5)
        _converts(db, website, goal, 7, hours_ago=0)
        db.commit()
        service = AlertService(db)

        [(found, count)] = service.check_goal_targets(_site(db, website))
        assert service.send_goal_target_alert(found, count, website["email"], "Shop")

        assert "reached 7" in mail[0][1]
        assert _column(db, goal, "target_alerted_on") is not None
        assert service.check_goal_targets(_site(db, website)) == [], "reported twice in a day"

    def test_the_webhook_carries_the_numbers(self, db, website, posted, monkeypatch):
        from app.services.email_service import email_service

        monkeypatch.setattr(email_service, "configured", False)
        set_rls_context(db, context="job")
        _enable(db, website, webhook_url="https://hooks.example.com/a")
        goal = _goal(db, website, daily_target=5)
        _converts(db, website, goal, 5, hours_ago=0)
        db.commit()
        service = AlertService(db)

        [(found, count)] = service.check_goal_targets(_site(db, website))
        assert service.send_goal_target_alert(found, count, website["email"], "Shop")

        payload = posted[0][1]
        assert payload["event"] == "goal_target"
        assert payload["conversions_today"] == 5 and payload["daily_target"] == 5
        assert payload["text"] == "Order placed on Shop has reached 5 conversions today, against a target of 5."


# --- the API -------------------------------------------------------------------


def _goals_url(website, goal_id=None):
    tail = f"/{goal_id}" if goal_id else ""
    return f"/api/v1/analytics/goals{tail}?website_id={website['id']}"


class TestTheApi:
    def test_a_goal_is_created_with_a_target(self, owner_client, website):
        response = owner_client.post(_goals_url(website),
                               json={"name": "Lead", "event_name": "lead", "daily_target": 20})

        assert response.status_code == 201, response.text
        assert response.json()["daily_target"] == 20

    @pytest.mark.parametrize("target", [0, -3])
    def test_a_target_below_one_is_refused(self, owner_client, website, target):
        response = owner_client.post(_goals_url(website),
                               json={"name": "Lead", "event_name": "lead", "daily_target": target})

        assert response.status_code == 422

    def test_an_update_without_it_keeps_it_and_a_new_one_reports_afresh(
        self, owner_client, db, website):
        made = owner_client.post(_goals_url(website),
                           json={"name": "Lead", "event_name": "lead", "daily_target": 20}).json()
        db.execute(text("UPDATE goals SET target_alerted_on = current_date WHERE id = :g"), {"g": made["id"]})
        db.commit()

        renamed = owner_client.put(_goals_url(website, made["id"]),
                             json={"name": "A lead", "event_name": "lead"})
        assert renamed.json()["daily_target"] == 20
        assert _column(db, made["id"], "target_alerted_on") is not None

        raised = owner_client.put(_goals_url(website, made["id"]),
                            json={"name": "A lead", "event_name": "lead", "daily_target": 40})
        assert raised.json()["daily_target"] == 40
        db.expire_all()
        assert _column(db, made["id"], "target_alerted_on") is None

        cleared = owner_client.put(_goals_url(website, made["id"]),
                             json={"name": "A lead", "event_name": "lead", "daily_target": None})
        assert cleared.json()["daily_target"] is None

    def test_the_quiet_goal_switch_is_saved_and_left_alone(self, owner_client, website):
        url = f"/api/v1/analytics/alerts/{website['id']}"
        off = owner_client.put(url,
                         json={"spike_threshold": 2.0, "email_enabled": True, "goal_quiet_enabled": False})
        assert off.status_code == 200, off.text
        assert off.json()["goal_quiet_enabled"] is False

        older_client = owner_client.put(url,
                                  json={"spike_threshold": 3.0, "email_enabled": True})
        assert older_client.json()["goal_quiet_enabled"] is False
