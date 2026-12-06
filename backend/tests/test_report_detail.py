"""A report in full: every row, searched, sorted and paged (#207).

The lists on the analytics page stop at ten. What can go wrong in the long
version is the arithmetic of the edges: a share measured against the searched
rows instead of the period, a count of rows that is the page's and not the
report's, another website's rows, a page past the end that looks like an
empty site.
"""
import csv
import io
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.services.filters import FilterSet
from app.services.report_detail import PER_PAGE, REPORTS, report_detail

NOW = datetime.now(timezone.utc)
START, END = NOW - timedelta(days=7), NOW + timedelta(minutes=1)


def _pageview(db, website_id, visitor, path="/", hours_ago=1, **values):
    names = "".join(f", {name}" for name in values)
    binds = "".join(f", :{name}" for name in values)
    db.execute(
        text(
            'INSERT INTO pageviews (website_id, path, visitor_hash, "timestamp"'
            f"{names}) VALUES (:w, :p, :v, :t{binds})"
        ),
        {"w": website_id, "p": path, "v": visitor, "t": NOW - timedelta(hours=hours_ago), **values},
    )


def _detail(db, website, name="page", **kwargs):
    return report_detail(db, website["id"], REPORTS[name], START, END, **kwargs)


def test_rows_carry_visitors_views_and_a_share_of_the_period(db, website):
    for visitor in ("a", "b", "c"):
        _pageview(db, website["id"], visitor, "/pricing?plan=pro")
    _pageview(db, website["id"], "a", "/pricing")
    for _ in range(4):
        _pageview(db, website["id"], "d", "/blog")

    detail = _detail(db, website)

    assert [(r["value"], r["visitors"], r["views"]) for r in detail["rows"]] == [
        ("/pricing", 3, 4),
        ("/blog", 1, 4),
    ]
    assert [r["share"] for r in detail["rows"]] == [50.0, 50.0]
    assert (detail["total_views"], detail["total_visitors"], detail["row_count"]) == (8, 4, 2)


def test_sorting_by_views_puts_the_reloaded_page_first(db, website):
    for visitor in ("a", "b"):
        _pageview(db, website["id"], visitor, "/read-by-two")
    for _ in range(5):
        _pageview(db, website["id"], "c", "/reloaded")

    assert _detail(db, website)["rows"][0]["value"] == "/read-by-two"
    assert _detail(db, website, sort="views")["rows"][0]["value"] == "/reloaded"


def test_a_search_narrows_the_rows_and_not_what_they_are_a_share_of(db, website):
    _pageview(db, website["id"], "a", "/blog/one")
    _pageview(db, website["id"], "b", "/blog/two")
    _pageview(db, website["id"], "c", "/pricing")
    _pageview(db, website["id"], "d", "/pricing")

    detail = _detail(db, website, search=" BLOG ")

    assert sorted(r["value"] for r in detail["rows"]) == ["/blog/one", "/blog/two"]
    assert detail["row_count"] == 2
    assert [r["share"] for r in detail["rows"]] == [25.0, 25.0]
    assert detail["total_views"] == 4


def test_what_a_search_gives_a_meaning_to_is_only_itself(db, website):
    _pageview(db, website["id"], "a", "/50%_off")
    _pageview(db, website["id"], "b", "/50xyoff")

    assert [r["value"] for r in _detail(db, website, search="%_")["rows"]] == ["/50%_off"]


def test_pages_of_rows_and_the_count_of_all_of_them(db, website):
    for n in range(PER_PAGE + 3):
        _pageview(db, website["id"], f"v{n}", f"/page-{n:03d}")

    first = _detail(db, website)
    second = _detail(db, website, page=2)
    beyond = _detail(db, website, page=9)

    assert (len(first["rows"]), first["row_count"], first["pages"]) == (PER_PAGE, PER_PAGE + 3, 2)
    assert len(second["rows"]) == 3
    assert not {r["value"] for r in first["rows"]} & {r["value"] for r in second["rows"]}
    # Past the end is an empty page of a report that still has rows.
    assert (beyond["rows"], beyond["row_count"], beyond["pages"]) == ([], PER_PAGE + 3, 2)


def test_rows_without_a_value_are_unknown_where_the_report_lists_them(db, website):
    _pageview(db, website["id"], "a", browser="Firefox")
    _pageview(db, website["id"], "b")
    _pageview(db, website["id"], "c", utm_content="banner")

    browsers = {r["value"]: r["visitors"] for r in _detail(db, website, "browser")["rows"]}
    contents = {r["value"]: r["visitors"] for r in _detail(db, website, "utm_content")["rows"]}

    assert browsers == {"Firefox": 1, "Unknown": 2}
    assert contents == {"banner": 1}


def test_the_sites_own_pages_are_not_referrers(db, website):
    own = website["domain"].rstrip("/")
    _pageview(db, website["id"], "a", referrer=f"{own}/pricing")
    _pageview(db, website["id"], "b", referrer="https://news.example.org/story")

    assert [r["value"] for r in _detail(db, website, "referrer")["rows"]] == [
        "https://news.example.org/story"
    ]


def test_filters_and_the_period_apply(db, website):
    _pageview(db, website["id"], "a", "/in", country="SE")
    _pageview(db, website["id"], "b", "/other-country", country="NO")
    _pageview(db, website["id"], "c", "/too-old", hours_ago=24 * 30, country="SE")

    detail = _detail(db, website, filters=FilterSet.from_query({"country": "SE"}))

    assert [r["value"] for r in detail["rows"]] == ["/in"]
    assert detail["total_views"] == 1


def test_engaged_visitors_are_counted_per_row(db, website):
    _pageview(db, website["id"], "a", "/read", engaged=True)
    _pageview(db, website["id"], "b", "/read")

    assert _detail(db, website)["rows"][0]["engaged"] == 1


def test_another_websites_rows_are_not_here(db, website, second_website):
    _pageview(db, second_website["id"], "a", "/theirs")
    assert _detail(db, website)["rows"] == []


# The page

def _url(website, name="page", query=""):
    return f"/dashboard/website/{website['id']}/report/{name}?range=7d{query}"


def test_the_page_lists_rows_and_links_each_to_the_analytics_page(owner_client, db, website):
    _pageview(db, website["id"], "a", "/pricing")
    db.commit()

    page = owner_client.get(_url(website))

    assert page.status_code == 200
    assert page.text.count("data-report-row") == 1
    assert f'href="/dashboard/website/{website["id"]}?range=7d&amp;page=/pricing"' in page.text
    assert 'style="' not in page.text.split("<body", 1)[1], "the page's CSP allows no style attribute"


def test_an_unknown_report_is_not_found(owner_client, website):
    assert owner_client.get(_url(website, "password")).status_code == 404


def test_a_strangers_website_is_not_found(owner_client, db):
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
    assert owner_client.get(f"/dashboard/website/{theirs}/report/page").status_code == 404


def test_the_page_says_so_when_a_search_finds_nothing(owner_client, db, website):
    _pageview(db, website["id"], "a", "/pricing")
    db.commit()

    page = owner_client.get(_url(website, query="&q=nowhere"))

    assert "data-report-empty" in page.text
    assert "nowhere" in page.text


def test_the_csv_holds_the_rows_and_no_formulas(owner_client, db, website):
    _pageview(db, website["id"], "a", "/pricing")
    _pageview(db, website["id"], "b", "/pricing")
    _pageview(db, website["id"], "c", utm_campaign="=HYPERLINK(1)")
    db.commit()

    pages = owner_client.get(_url(website, query="&format=csv"))
    tags = owner_client.get(_url(website, "utm_campaign", "&format=csv"))

    assert pages.headers["content-type"].startswith("text/csv")
    assert "attachment" in pages.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(pages.text)))
    assert rows[0][:2] == ["Page", "Visitors"]
    assert ["/pricing", "2", "0", "2", "66.7"] in rows
    assert list(csv.reader(io.StringIO(tags.text)))[1][0] == "'=HYPERLINK(1)"


def test_the_analytics_page_links_to_the_full_reports(owner_client, db, website):
    _pageview(db, website["id"], "a", "/pricing", referrer="https://news.example.org/x", country="SE", browser="Firefox")
    db.commit()

    page = owner_client.get(f"/dashboard/website/{website['id']}?range=7d")

    for name in ("page", "referrer", "country", "browser"):
        assert f'data-see-all="{name}"' in page.text, name
