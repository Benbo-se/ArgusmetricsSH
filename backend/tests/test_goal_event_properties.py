"""A goal on an event can ask for some of its properties (#208).

"purchase where plan is pro" and "purchase where plan is free" are two goals
on one event, and each converts only on the events that carry its pair.
"""
import pytest
from sqlalchemy import text

from app.models.goal import Goal
from app.services.goals_service import event_matches, normalise_event_properties, property_text
from tests.test_server_events import VISITOR, send, token  # noqa: F401  (fixture)

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Firefox/130.0"}


def _goal(db, website, name, event="purchase", properties=None):
    goal = Goal(website_id=website["id"], name=name, event_name=event, event_properties=properties)
    db.add(goal)
    db.commit()
    return goal.id


def _conversions(db, goal_id):
    return db.execute(
        text("SELECT count(*) FROM goal_conversions WHERE goal_id = :g"), {"g": goal_id}
    ).scalar()


def _event(client, website, properties=None, name="purchase"):
    body = {"tracking_code": website["tracking_code"], "event_name": name}
    if properties is not None:
        body["properties"] = properties
    return client.post("/api/v1/analytics/track-event", json=body, headers=UA)


# -- the rule ---------------------------------------------------------------

@pytest.mark.parametrize(
    "value, text_value",
    [("pro", "pro"), (5, "5"), (5.0, "5"), (5.5, "5.5"), (True, "true"), (False, "false"), (None, "null")],
)
def test_a_property_is_compared_as_text(value, text_value):
    assert property_text(value) == text_value


@pytest.mark.parametrize(
    "required, properties, matches",
    [
        (None, None, True),
        ({}, {"plan": "pro"}, True),
        ({"plan": "pro"}, {"plan": "pro", "seats": 3}, True),
        ({"plan": "pro"}, {"plan": "free"}, False),
        ({"plan": "pro"}, {}, False),
        ({"plan": "pro"}, None, False),
        ({"plan": "pro"}, {"Plan": "pro"}, False),
        ({"seats": "3"}, {"seats": 3}, True),
        ({"trial": "true"}, {"trial": True}, True),
        ({"plan": "pro", "seats": "3"}, {"plan": "pro"}, False),
    ],
)
def test_which_events_reach_a_goal(required, properties, matches):
    assert event_matches(required, properties) is matches


@pytest.mark.parametrize(
    "typed, stored",
    [
        ({" plan ": " pro "}, {"plan": "pro"}),
        ({"seats": 3, "trial": True}, {"seats": "3", "trial": "true"}),
        ({}, None),
        (None, None),
    ],
)
def test_properties_are_stored_one_way(typed, stored):
    assert normalise_event_properties(typed) == stored


@pytest.mark.parametrize(
    "typed, says",
    [
        ({"": "pro"}, "needs a name"),
        ({"plan": ""}, "Give plan a value"),
        ({"plan": ["a"]}, "one value"),
        ({f"k{i}": "v" for i in range(6)}, "at most 5"),
        ({"x" * 101: "v"}, "at most 100"),
    ],
)
def test_what_cannot_be_compared_is_refused_with_a_sentence(typed, says):
    with pytest.raises(ValueError) as refused:
        normalise_event_properties(typed)
    assert says in str(refused.value)


# -- tracking ---------------------------------------------------------------

def test_one_event_feeds_the_goals_it_matches(client, db, website):
    pro = _goal(db, website, "Pro", properties={"plan": "pro"})
    free = _goal(db, website, "Free", properties={"plan": "free"})
    any_ = _goal(db, website, "Any purchase")

    assert _event(client, website, {"plan": "pro"}).status_code == 200
    assert _event(client, website, {"plan": "pro"}).status_code == 200
    assert _event(client, website, {"plan": "free"}).status_code == 200
    assert _event(client, website).status_code == 200

    assert (_conversions(db, pro), _conversions(db, free), _conversions(db, any_)) == (2, 1, 4)


def test_an_event_no_goal_asks_for_is_still_stored(client, db, website):
    pro = _goal(db, website, "Pro", properties={"plan": "pro"})
    response = _event(client, website, {"plan": "enterprise"})
    assert response.status_code == 200, response.text
    assert _conversions(db, pro) == 0
    assert db.execute(
        text("SELECT count(*) FROM custom_events WHERE website_id = :w AND event_name = 'purchase'"),
        {"w": website["id"]},
    ).scalar() == 1


def test_the_server_api_matches_properties_too(client, db, website, token):
    pro = _goal(db, website, "Pro", properties={"plan": "pro"})
    free = _goal(db, website, "Free", properties={"plan": "free"})
    response = send(
        client, token,
        {"type": "event", "name": "purchase", "properties": {"plan": "pro"}, **VISITOR},
    )
    assert response.status_code in (200, 202), response.text
    assert (_conversions(db, pro), _conversions(db, free)) == (1, 0)


# -- the API ----------------------------------------------------------------

def _url(website, goal_id=None):
    return f"/api/v1/analytics/goals{'/' + str(goal_id) if goal_id else ''}?website_id={website['id']}"


def test_two_goals_on_one_event_may_ask_for_different_properties(owner_client, website):
    first = owner_client.post(_url(website), json={
        "name": "Pro", "event_name": "purchase", "event_properties": {"plan": "pro"}})
    second = owner_client.post(_url(website), json={
        "name": "Free", "event_name": "purchase", "event_properties": {"plan": "free"}})
    assert (first.status_code, second.status_code) == (201, 201), second.text
    assert first.json()["event_properties"] == {"plan": "pro"}

    same = owner_client.post(_url(website), json={
        "name": "Pro again", "event_name": "purchase", "event_properties": {"plan": "pro"}})
    assert same.status_code == 400
    assert "these properties" in same.text


def test_a_page_goal_takes_no_properties(owner_client, website):
    refused = owner_client.post(_url(website), json={
        "name": "Thanks", "path_pattern": "/thanks", "event_properties": {"plan": "pro"}})
    assert refused.status_code == 422
    assert "not on a page" in refused.text


def test_an_update_sets_keeps_and_clears_properties(owner_client, db, website):
    goal_id = _goal(db, website, "Purchase")
    url = _url(website, goal_id)

    set_ = owner_client.put(url, json={"name": "Pro", "event_name": "purchase",
                                       "event_properties": {"plan": "pro"}})
    assert set_.status_code == 200, set_.text
    assert set_.json()["event_properties"] == {"plan": "pro"}

    renamed = owner_client.put(url, json={"name": "Pro plan", "event_name": "purchase"})
    assert renamed.json()["event_properties"] == {"plan": "pro"}, "left out means kept"

    cleared = owner_client.put(url, json={"name": "Pro plan", "event_name": "purchase",
                                          "event_properties": {}})
    assert cleared.json()["event_properties"] is None


def test_an_update_may_not_make_a_twin(owner_client, db, website):
    _goal(db, website, "Pro", properties={"plan": "pro"})
    other = _goal(db, website, "Free", properties={"plan": "free"})
    twin = owner_client.put(_url(website, other), json={
        "name": "Free", "event_name": "purchase", "event_properties": {"plan": "pro"}})
    assert twin.status_code == 400


def test_the_goals_page_and_the_stats_carry_them(owner_client, db, website):
    _goal(db, website, "Pro", properties={"plan": "pro"})
    page = owner_client.get(f"/dashboard/website/{website['id']}/goals").text
    assert '"event_properties": {"plan": "pro"}' in page
    assert "data-goal-properties" in page
    stats = owner_client.get(f"/api/v1/analytics/goals/{website['id']}").json()
    assert stats["goals"][0]["event_properties"] == {"plan": "pro"}
