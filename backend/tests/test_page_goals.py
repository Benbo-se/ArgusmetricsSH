"""A goal can be a page: a pageview that matches its pattern converts (#208)."""
import pytest
from sqlalchemy import text

from app.models.goal import Goal, GoalConversion
from app.services.goals_service import normalise_path_pattern, record_page_goals


def _goal(db, website, pattern, name="Thanks"):
    goal = Goal(website_id=website["id"], name=name, path_pattern=pattern)
    db.add(goal)
    db.flush()
    return goal


def _conversions(db, goal):
    return db.query(GoalConversion).filter(GoalConversion.goal_id == goal.id).count()


@pytest.mark.parametrize(
    "typed, stored",
    [
        ("/thanks", "/thanks"),
        ("  /thanks/  ", "/thanks"),
        ("/", "/"),
        ("/order/*/done", "/order/*/done"),
        ("/blog/**", "/blog/*"),
    ],
)
def test_a_pattern_is_stored_one_way(typed, stored):
    assert normalise_path_pattern(typed) == stored


@pytest.mark.parametrize("typed", ["thanks", "https://example.com/thanks", "/thanks?x=1", "/a b", "", "/x#top"])
def test_what_is_not_a_page_is_refused_with_a_sentence(typed):
    with pytest.raises(ValueError) as refused:
        normalise_path_pattern(typed)
    assert str(refused.value)


@pytest.mark.parametrize(
    "pattern, path, reached",
    [
        ("/thanks", "/thanks", True),
        ("/thanks", "/thanks/", True),
        ("/thanks", "/thanks?order=17&utm_source=x", True),
        ("/thanks", "/thanks-a-lot", False),
        ("/thanks", "/en/thanks", False),
        ("/thanks*", "/thanks-a-lot", True),
        ("/order/*/done", "/order/1042/done", True),
        ("/order/*/done", "/order/1042/pay", False),
        ("/blog/*", "/blog/a/b", True),
        ("/blog/*", "/blog", False),
        ("/", "/", True),
        ("/", "/pricing", False),
        # The characters LIKE gives a meaning to are only themselves here.
        ("/50%_off", "/50%_off", True),
        ("/50%_off", "/50xyoff", False),
        ("/a_b", "/axb", False),
    ],
)
def test_which_pageviews_reach_a_page_goal(db, website, pattern, path, reached):
    goal = _goal(db, website, pattern)
    assert record_page_goals(db, website["id"], path, "v" * 64) == (1 if reached else 0)
    assert _conversions(db, goal) == (1 if reached else 0)


def test_an_event_goal_is_never_reached_by_a_page(db, website):
    goal = Goal(website_id=website["id"], name="Signed up", event_name="signup")
    db.add(goal)
    db.flush()
    assert record_page_goals(db, website["id"], "/signup", "v" * 64) == 0
    assert _conversions(db, goal) == 0


def test_another_websites_goal_is_not_reached(db, website, second_website):
    theirs = _goal(db, second_website, "/thanks")
    assert record_page_goals(db, website["id"], "/thanks", "v" * 64) == 0
    assert _conversions(db, theirs) == 0


def test_a_tracked_pageview_converts(client, db, website):
    goal = _goal(db, website, "/thanks*")
    for path in ("/pricing", "/thanks?order=17"):
        response = client.post(
            "/api/v1/analytics/track",
            json={"tracking_code": website["tracking_code"], "path": path},
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Firefox/130.0"},
        )
        assert response.status_code == 200, response.text
    assert _conversions(db, goal) == 1


def test_a_goal_is_an_event_or_a_page_never_both_or_neither(db, website):
    for kwargs in ({}, {"event_name": "x", "path_pattern": "/x"}):
        with pytest.raises(Exception):
            with db.begin_nested():
                db.add(Goal(website_id=website["id"], name="Broken", **kwargs))
                db.flush()


def test_creating_a_page_goal_through_the_api(owner_client, db, website):
    created = owner_client.post(
        f"/api/v1/analytics/goals?website_id={website['id']}",
        json={"name": "Order placed", "path_pattern": "/order/*/done/"},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["path_pattern"] == "/order/*/done"
    assert body["event_name"] is None

    again = owner_client.post(
        f"/api/v1/analytics/goals?website_id={website['id']}",
        json={"name": "Same page", "path_pattern": "/order/*/done"},
    )
    assert again.status_code == 400
    assert "page" in again.text


@pytest.mark.parametrize(
    "body",
    [
        {"name": "Neither"},
        {"name": "Both", "event_name": "x", "path_pattern": "/x"},
        {"name": "No slash", "path_pattern": "thanks"},
    ],
)
def test_the_api_refuses_a_goal_that_is_not_one_thing(owner_client, website, body):
    refused = owner_client.post(
        f"/api/v1/analytics/goals?website_id={website['id']}", json=body
    )
    assert refused.status_code == 422, refused.text


def test_a_goal_can_be_turned_from_an_event_into_a_page(owner_client, db, website):
    goal = Goal(website_id=website["id"], name="Signed up", event_name="signup")
    db.add(goal)
    db.flush()
    updated = owner_client.put(
        f"/api/v1/analytics/goals/{goal.id}?website_id={website['id']}",
        json={"name": "Signed up", "path_pattern": "/welcome"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json() == {**updated.json(), "event_name": None, "path_pattern": "/welcome"}


def test_the_goals_page_shows_a_page_goal(owner_client, db, website):
    _goal(db, website, "/thanks*", name="Thanked")
    page = owner_client.get(f"/dashboard/website/{website['id']}/goals")
    assert page.status_code == 200
    assert '"path_pattern": "/thanks*"' in page.text
    assert 'data-goal-kind="page"' in page.text
