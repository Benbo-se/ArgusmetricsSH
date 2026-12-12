"""The campaign report: what each tagged link brought.

The dashboard listed campaigns by pageviews and stopped there. Whether the
spring campaign led to a single order was a question you answered by
filtering the page on it, one campaign at a time, and reading the revenue
page with the same filter. This is that, for every campaign at once.

What can go wrong is arithmetic that looks plausible: an order counted once
per pageview, a total that is the rows added up when the rows overlap, a
refund that adds, another website's orders.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.services.campaign_report import MAX_ROWS, campaign_report
from app.services.filters import FilterSet

NOW = datetime.now(timezone.utc)
START, END = NOW - timedelta(days=7), NOW + timedelta(minutes=1)
SPRING = {"utm_source": "google", "utm_medium": "cpc", "utm_campaign": "spring"}
LETTER = {"utm_source": "newsletter", "utm_medium": "email", "utm_campaign": "march"}


def _pageview(db, website_id, visitor, hours_ago=1, **values):
    names = "".join(f", {name}" for name in values)
    binds = "".join(f", :{name}" for name in values)
    db.execute(
        text(
            'INSERT INTO pageviews (website_id, path, visitor_hash, "timestamp"'
            f"{names}) VALUES (:w, '/', :v, :t{binds})"
        ),
        {"w": website_id, "v": visitor, "t": NOW - timedelta(hours=hours_ago), **values},
    )
    db.commit()


def _conversion(db, website_id, goal_id, visitor, hours_ago=1):
    db.execute(
        text(
            'INSERT INTO goal_conversions (goal_id, website_id, visitor_hash, "timestamp") '
            "VALUES (:g, :w, :v, :t)"
        ),
        {"g": goal_id, "w": website_id, "v": visitor, "t": NOW - timedelta(hours=hours_ago)},
    )
    db.commit()


def _order(db, website_id, visitor, revenue, kind="purchase", transaction=None, currency="SEK", hours_ago=1):
    db.execute(
        text(
            "INSERT INTO ecommerce_events (website_id, event_type, event_name, transaction_id, "
            'revenue, currency, visitor_hash, "timestamp") '
            "VALUES (:w, :k, :k, :x, :r, :c, :v, :t)"
        ),
        {
            "w": website_id, "k": kind, "x": transaction or f"order-{visitor}-{revenue}",
            "r": revenue, "c": currency, "v": visitor, "t": NOW - timedelta(hours=hours_ago),
        },
    )
    db.commit()


def _report(db, website, **extra):
    extra.setdefault("currency", "SEK")
    return campaign_report(db, website["id"], START, END, **extra)


def _named(report, campaign):
    return next(row for row in report["rows"] if row["utm_campaign"] == campaign)


def test_a_row_is_the_campaigns_visitors_and_what_they_did(db, website, goal):
    w = website["id"]
    # Anna came through the ad, read three pages, converted and ordered.
    for _ in range(3):
        _pageview(db, w, "anna", **SPRING)
    _conversion(db, w, goal["id"], "anna")
    _order(db, w, "anna", 349)
    # Bo came through it too and left.
    _pageview(db, w, "bo", **SPRING)
    # Cia came from the newsletter and ordered twice.
    _pageview(db, w, "cia", scroll_depth=60, **LETTER)
    _order(db, w, "cia", 100)
    _order(db, w, "cia", 50)
    # Dan typed the address. He is a visitor of the site and of no campaign.
    _pageview(db, w, "dan")
    _order(db, w, "dan", 999)

    report = _report(db, website)
    spring, march = _named(report, "spring"), _named(report, "march")

    assert [row["utm_campaign"] for row in report["rows"]] == ["spring", "march"], "largest first"
    assert (spring["utm_source"], spring["utm_medium"]) == ("google", "cpc")
    assert spring["visitors"] == 2 and spring["views"] == 4
    # Three pageviews did not make three orders or three conversions.
    assert spring["conversions"] == 1 and spring["converters"] == 1 and spring["rate"] == 50.0
    assert spring["orders"] == 1 and spring["revenue"] == 349.0
    assert spring["revenue_per_visitor"] == 174.5

    assert march["visitors"] == 1 and march["engaged"] == 1 and march["engaged_rate"] == 100.0
    assert march["conversions"] == 0 and march["rate"] == 0.0
    assert march["orders"] == 2 and march["revenue"] == 150.0

    # Dan's order is nobody's campaign, and he is still one of the site's four.
    assert report["total"]["revenue"] == 499.0 and report["total"]["orders"] == 3
    assert report["total"]["visitors"] == 3 and report["site_visitors"] == 4


def test_the_total_counts_a_visitor_in_two_campaigns_once(db, website, goal):
    w = website["id"]
    _pageview(db, w, "eva", **SPRING)
    _pageview(db, w, "eva", **LETTER)
    _conversion(db, w, goal["id"], "eva")
    _order(db, w, "eva", 200)

    report = _report(db, website)

    # She is in both rows, with what she did: either link could claim her.
    for campaign in ("spring", "march"):
        row = _named(report, campaign)
        assert (row["visitors"], row["conversions"], row["orders"], row["revenue"]) == (1, 1, 1, 200.0)
    # And once in the total, which is why it is not the rows added up.
    total = report["total"]
    assert (total["visitors"], total["conversions"], total["orders"], total["revenue"]) == (1, 1, 1, 200.0)


def test_a_refund_takes_away_and_is_not_an_order(db, website):
    w = website["id"]
    _pageview(db, w, "fia", **SPRING)
    _order(db, w, "fia", 300, transaction="t1")
    _order(db, w, "fia", 100, kind="refund", transaction="t1")

    spring = _named(_report(db, website), "spring")
    assert spring["revenue"] == 200.0 and spring["orders"] == 1


def test_what_is_outside_the_question_stays_outside(db, website, second_website, goal):
    w = website["id"]
    _pageview(db, w, "gus", **SPRING)
    _order(db, w, "gus", 100)
    # Another currency, another period, another website, another goal.
    _order(db, w, "gus", 77, currency="EUR")
    _order(db, w, "gus", 55, hours_ago=24 * 30)
    _pageview(db, second_website["id"], "gus", **SPRING)
    _order(db, second_website["id"], "gus", 4000)
    _conversion(db, w, goal["id"], "gus")
    other_goal = db.execute(
        text("INSERT INTO goals (website_id, name, event_name, created_at) VALUES (:w, 'Other', 'other', now()) RETURNING id"),
        {"w": w},
    ).scalar()
    db.commit()
    _conversion(db, w, other_goal, "gus")
    _conversion(db, w, other_goal, "gus")

    spring = _named(_report(db, website), "spring")
    assert spring["visitors"] == 1 and spring["revenue"] == 100.0 and spring["orders"] == 1
    assert spring["conversions"] == 3, "all goals, when none is chosen"

    assert _named(_report(db, website, goal_id=goal["id"]), "spring")["conversions"] == 1
    assert _named(_report(db, website, goal_id=other_goal), "spring")["conversions"] == 2
    assert _named(_report(db, website, currency="EUR"), "spring")["revenue"] == 77.0


def test_a_filter_narrows_who_can_belong(db, website):
    w = website["id"]
    _pageview(db, w, "hal", country="SE", **SPRING)
    _order(db, w, "hal", 100)
    _pageview(db, w, "ida", country="NO", **SPRING)
    _order(db, w, "ida", 40)

    report = _report(db, website, filters=FilterSet.of(country="SE"))
    spring = _named(report, "spring")
    assert spring["visitors"] == 1 and spring["revenue"] == 100.0
    assert report["site_visitors"] == 1


def test_hosting_traffic_is_no_campaigns_visitor(db, website):
    w = website["id"]
    _pageview(db, w, "jon", **SPRING)
    _pageview(db, w, "crawler", traffic_class="hosting", **SPRING)

    assert _named(_report(db, website), "spring")["visitors"] == 1


def test_half_tagged_links_and_none_at_all(db, website):
    w = website["id"]
    assert _report(db, website) == {
        "rows": [], "left_out": 0, "site_visitors": 0,
        "total": {
            "visitors": 0, "views": 0, "engaged": 0, "engaged_rate": None,
            "conversions": 0, "converters": 0, "rate": None,
            "orders": 0, "revenue": 0.0, "revenue_per_visitor": None,
        },
    }

    # A link with only a source is still a tagged link, and its own row.
    _pageview(db, w, "kim", utm_source="partner")
    _pageview(db, w, "lea", utm_source="partner")
    _pageview(db, w, "lea", utm_source="partner", utm_campaign="autumn")
    rows = _report(db, website)["rows"]
    assert [(r["utm_source"], r["utm_medium"], r["utm_campaign"], r["visitors"]) for r in rows] == [
        ("partner", None, None, 2),
        ("partner", None, "autumn", 1),
    ]


def test_a_tag_per_recipient_does_not_make_an_endless_page(db, website):
    w = website["id"]
    for n in range(MAX_ROWS + 5):
        _pageview(db, w, f"v{n}", utm_source="mail", utm_campaign=f"recipient-{n:04d}")

    report = _report(db, website)
    assert len(report["rows"]) == MAX_ROWS and report["left_out"] == 5
    assert report["total"]["visitors"] == MAX_ROWS + 5


class TestThePage:
    def test_it_shows_the_rows_and_links_each_to_its_visitors(self, owner_client, db, website, goal):
        w = website["id"]
        _pageview(db, w, "anna", **SPRING)
        _conversion(db, w, goal["id"], "anna")
        _order(db, w, "anna", 349)
        _pageview(db, w, "dan")

        page = owner_client.get(f"/dashboard/website/{w}/campaigns?range=7d")
        assert page.status_code == 200
        body = page.text
        assert "1 of 2" in body and "arrived through a tagged link" in body
        assert body.count("data-campaign-row") == 1
        assert ">spring<" in body and "google" in body and "cpc" in body
        assert "349" in body and "SEK" in body
        # The row opens the analytics page narrowed to the campaign, same period.
        assert (
            f'href="/dashboard/website/{w}?range=7d&amp;utm_source=google&amp;utm_medium=cpc&amp;utm_campaign=spring"'
            in body
        )
        # Nothing here may carry a style attribute: the page's CSP refuses them.
        assert "style=" not in body.split("<main", 1)[-1]

    def test_without_orders_there_is_no_revenue_column(self, owner_client, db, website):
        _pageview(db, website["id"], "anna", **SPRING)

        body = owner_client.get(f"/dashboard/website/{website['id']}/campaigns").text
        assert "data-campaign-row" in body
        assert "Revenue" not in body.split("data-campaign-total", 1)[1].split("camp-notes", 1)[0]
        # And without a goal, the way to get conversions is said.
        assert "Create a goal" in body

    def test_an_empty_period_explains_what_a_campaign_is(self, owner_client, db, website):
        _pageview(db, website["id"], "dan")

        body = owner_client.get(f"/dashboard/website/{website['id']}/campaigns").text
        assert "data-campaign-empty" in body and "utm_source=newsletter" in body
        assert "data-campaign-row" not in body

    def test_a_goal_can_be_chosen_and_somebody_elses_cannot(self, owner_client, db, website, second_website, goal):
        w = website["id"]
        _pageview(db, w, "anna", **SPRING)
        _conversion(db, w, goal["id"], "anna")
        foreign = db.execute(
            text("INSERT INTO goals (website_id, name, event_name, created_at) VALUES (:w, 'Foreign goal', 'x', now()) RETURNING id"),
            {"w": second_website["id"]},
        ).scalar()
        db.commit()

        chosen = owner_client.get(f"/dashboard/website/{w}/campaigns?conversions={goal['id']}").text
        assert "Test goal" in chosen.split("data-campaign-total", 1)[1]
        # A goal of another website is ignored, and the page is all goals.
        other = owner_client.get(f"/dashboard/website/{w}/campaigns?conversions={foreign}").text
        assert "Foreign goal" not in other and "Conversions" in other

    def test_somebody_elses_website_is_not_found(self, owner_client, db):
        db.execute(text("INSERT INTO users (email, is_verified, created_at) VALUES ('stranger@example.com', true, now())"))
        theirs = db.execute(
            text(
                "INSERT INTO websites (name, domain, user_email, tracking_code, verification_token, is_verified,"
                " is_active, email_reports_enabled, is_public, public_password_enabled, created_at)"
                " VALUES ('Theirs', 'https://theirs.example.com', 'stranger@example.com', 'thr12345', 'tok-thr',"
                " true, true, false, false, false, now()) RETURNING id"
            )
        ).scalar()
        db.commit()
        _pageview(db, theirs, "anna", **SPRING)

        assert owner_client.get(f"/dashboard/website/{theirs}/campaigns").status_code == 404

    def test_the_sidebar_leads_here(self, owner_client, website):
        body = owner_client.get(f"/dashboard/website/{website['id']}/goals").text
        assert f'href="/dashboard/website/{website["id"]}/campaigns"' in body
