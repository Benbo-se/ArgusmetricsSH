"""A goal can carry a fixed value per conversion (#208).

For a site with no orders to measure a goal by: the owner says what a lead
or a booking is worth, and the goals page multiplies.
"""
from datetime import datetime, timedelta, timezone

import pytest

from app.models.goal import Goal, GoalConversion
from app.services.goals_service import normalise_goal_value


def _goal(db, website, name="Lead", event="lead", **kwargs):
    goal = Goal(website_id=website["id"], name=name, event_name=event, **kwargs)
    db.add(goal)
    db.flush()
    return goal


def _convert(db, goal, times, visitor="v"):
    now = datetime.now(timezone.utc) - timedelta(hours=1)
    for i in range(times):
        db.add(GoalConversion(
            goal_id=goal.id, website_id=goal.website_id,
            visitor_hash=(visitor + str(i)).ljust(64, "0"), timestamp=now,
        ))
    db.flush()


def _goals_url(website, goal_id=None):
    tail = f"/{goal_id}" if goal_id else ""
    return f"/api/v1/analytics/goals{tail}?website_id={website['id']}"


# -- the rule ---------------------------------------------------------------

@pytest.mark.parametrize(
    "value, currency, stored",
    [
        (500, "sek", (500.0, "SEK")),
        (12.345, " eur ", (12.35, "EUR")),
        (0.01, "USD", (0.01, "USD")),
        (None, None, (None, None)),
        # A currency alone goes with the value it was for: none.
        (None, "SEK", (None, None)),
        (None, "", (None, None)),
    ],
)
def test_a_value_is_stored_one_way(value, currency, stored):
    assert normalise_goal_value(value, currency) == stored


@pytest.mark.parametrize(
    "value, currency, says",
    [
        (0, "SEK", "more than zero"),
        (-5, "SEK", "more than zero"),
        (0.001, "SEK", "more than zero"),
        (500, None, "currency"),
        (500, "", "currency"),
        (500, "KRONOR", "three letters"),
        (500, "S1K", "three letters"),
        (500, "ÅÄÖ", "three letters"),
        (2_000_000_000, "SEK", "more than one conversion"),
        (float("nan"), "SEK", "number"),
        (float("inf"), "SEK", "number"),
    ],
)
def test_what_is_not_a_value_is_refused_with_a_sentence(value, currency, says):
    with pytest.raises(ValueError) as refused:
        normalise_goal_value(value, currency)
    assert says in str(refused.value)


def test_the_database_holds_both_or_neither(db, website):
    for kwargs in ({"value": 5}, {"currency": "SEK"}, {"value": 0, "currency": "SEK"},
                   {"value": -1, "currency": "SEK"}):
        with pytest.raises(Exception):
            with db.begin_nested():
                _goal(db, website, event=f"x{len(kwargs)}", **kwargs)


# -- the API ----------------------------------------------------------------

def test_a_goal_is_created_with_a_value(owner_client, website):
    created = owner_client.post(
        _goals_url(website),
        json={"name": "Lead", "event_name": "lead", "value": 500, "currency": "sek"},
    )
    assert created.status_code == 201, created.text
    assert created.json()["value"] == 500.0
    assert created.json()["currency"] == "SEK"


def test_a_goal_without_a_value_has_none(owner_client, website):
    created = owner_client.post(_goals_url(website), json={"name": "Lead", "event_name": "lead"})
    assert created.status_code == 201, created.text
    assert created.json()["value"] is None
    assert created.json()["currency"] is None


@pytest.mark.parametrize(
    "extra, says",
    [
        ({"value": 500}, "currency"),
        ({"value": 0, "currency": "SEK"}, "more than zero"),
        ({"value": 500, "currency": "kronor"}, "three letters"),
    ],
)
def test_the_api_refuses_a_value_it_cannot_use(owner_client, website, extra, says):
    refused = owner_client.post(
        _goals_url(website), json={"name": "Lead", "event_name": "lead", **extra}
    )
    assert refused.status_code == 422, refused.text
    assert says in refused.text


def test_an_update_sets_changes_and_clears_the_value(owner_client, db, website):
    goal = _goal(db, website)
    url = _goals_url(website, goal.id)

    set_ = owner_client.put(url, json={"name": "Lead", "event_name": "lead", "value": 500, "currency": "SEK"})
    assert set_.status_code == 200, set_.text
    assert (set_.json()["value"], set_.json()["currency"]) == (500.0, "SEK")

    changed = owner_client.put(url, json={"name": "Lead", "event_name": "lead", "value": 750.5, "currency": "EUR"})
    assert (changed.json()["value"], changed.json()["currency"]) == (750.5, "EUR")

    cleared = owner_client.put(url, json={"name": "Lead", "event_name": "lead", "value": None, "currency": None})
    assert (cleared.json()["value"], cleared.json()["currency"]) == (None, None)
    db.refresh(goal)
    assert goal.value is None and goal.currency is None


def test_an_update_that_says_nothing_of_the_value_keeps_it(owner_client, db, website):
    """A client written before goals had a value renames through PUT."""
    goal = _goal(db, website, value=500, currency="SEK")
    renamed = owner_client.put(
        _goals_url(website, goal.id), json={"name": "Lead form", "event_name": "lead"}
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Lead form"
    assert (renamed.json()["value"], renamed.json()["currency"]) == (500.0, "SEK")


def test_the_stats_say_what_a_goal_is_worth(owner_client, db, website):
    valued = _goal(db, website, value=500, currency="SEK")
    plain = _goal(db, website, name="Newsletter", event="newsletter")
    _convert(db, valued, 3)
    _convert(db, plain, 2, visitor="w")

    stats = owner_client.get(f"/api/v1/analytics/goals/{website['id']}")
    assert stats.status_code == 200, stats.text
    by_name = {g["name"]: g for g in stats.json()["goals"]}
    assert by_name["Lead"]["worth"] == 1500.0
    assert by_name["Lead"]["value"] == 500.0
    assert by_name["Lead"]["currency"] == "SEK"
    assert by_name["Newsletter"]["worth"] is None
    assert by_name["Newsletter"]["value"] is None


def test_the_stats_hold_a_page_goal(owner_client, db, website):
    """A page goal has no event name, which the stats used to require."""
    goal = Goal(website_id=website["id"], name="Thanks", path_pattern="/thanks",
                value=200, currency="SEK")
    db.add(goal)
    db.flush()
    _convert(db, goal, 2)
    stats = owner_client.get(f"/api/v1/analytics/goals/{website['id']}")
    assert stats.status_code == 200, stats.text
    (row,) = stats.json()["goals"]
    assert row["event_name"] is None
    assert row["path_pattern"] == "/thanks"
    assert row["worth"] == 400.0


# -- the page ---------------------------------------------------------------

def test_the_goals_page_carries_the_value(owner_client, db, website):
    _goal(db, website, value=500, currency="SEK")
    page = owner_client.get(f"/dashboard/website/{website['id']}/goals")
    assert page.status_code == 200
    assert '"value": 500.0' in page.text
    assert '"value_currency": "SEK"' in page.text
    assert 'data-value-currency="SEK"' in page.text
    assert "data-goal-worth" in page.text
    assert "data-goal-value" in page.text


def test_a_site_with_no_valued_goals_starts_the_form_without_a_currency(owner_client, db, website):
    _goal(db, website)
    page = owner_client.get(f"/dashboard/website/{website['id']}/goals")
    assert 'data-value-currency=""' in page.text
    assert '"value": null' in page.text
