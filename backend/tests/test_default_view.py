"""A website's default view (#298): the filters its overview opens with.

House We's owner had to filter to Sweden and to engaged visitors by hand on
every visit to see the real traffic. Saved once, the overview opens there.
"""
from sqlalchemy import text

from app.routers.dashboard import default_view_of


def _view(db, website):
    return db.execute(text("SELECT default_view FROM websites WHERE id = :w"),
                      {"w": website["id"]}).scalar()


def _set_view(db, website, view):
    db.execute(text("UPDATE websites SET default_view = :v WHERE id = :w"),
               {"v": view, "w": website["id"]})
    db.commit()


def test_only_filters_are_kept_and_normalised():
    assert default_view_of("range=30d&country=SE&engagement=engaged&compare=previous") == \
        default_view_of("engagement=engaged&country=SE")
    assert "range" not in default_view_of("range=30d&country=SE")
    assert default_view_of("range=30d&compare=previous") is None
    assert default_view_of("") is None
    assert default_view_of("nonsense=1&country=") is None


def test_the_overview_opens_on_the_default_view(owner_client, db, website):
    _set_view(db, website, "country=SE")
    base = f"/dashboard/website/{website['id']}"

    r = owner_client.get(base, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"{base}?country=SE"

    r = owner_client.get(f"{base}?range=30d", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"{base}?range=30d&country=SE"

    # Filters in the address, or the view=all that Clear all leaves, are
    # what is shown.
    for query in ("country=NO", "view=all", "range=30d&view=all"):
        r = owner_client.get(f"{base}?{query}", follow_redirects=False)
        assert r.status_code == 200, query
    assert "Back to the default view" in r.text


def test_without_a_default_nothing_moves(owner_client, website):
    r = owner_client.get(f"/dashboard/website/{website['id']}", follow_redirects=False)
    assert r.status_code == 200
    assert "Open with these filters" not in r.text


def test_save_then_stop(owner_client, db, website):
    base = f"/dashboard/website/{website['id']}"
    r = owner_client.post(f"{base}/default-view",
                          data={"view": "country=SE&range=30d", "back": "range=30d&country=SE"},
                          follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"{base}?range=30d&country=SE"
    assert _view(db, website) == "country=SE"

    page = owner_client.get(f"{base}?range=30d&country=SE")
    assert "Opens with these filters" in page.text

    page = owner_client.get(f"{base}?country=NO")
    assert "Open with these filters" in page.text

    r = owner_client.post(f"{base}/default-view", data={"view": "", "back": "range=7d"},
                          follow_redirects=False)
    assert r.headers["location"] == f"{base}?range=7d&view=all"
    assert _view(db, website) is None


def test_the_way_back_is_built_here(owner_client, website):
    base = f"/dashboard/website/{website['id']}"
    r = owner_client.post(f"{base}/default-view",
                          data={"view": "country=SE", "back": "next=https://evil.example&country=SE"},
                          follow_redirects=False)
    assert r.headers["location"] == f"{base}?country=SE"


def test_someone_elses_website_is_404(owner_client, db, second_website):
    db.execute(text("INSERT INTO users (email, is_verified, created_at)"
                    " VALUES ('other-owner@example.com', true, now()) ON CONFLICT DO NOTHING"))
    db.execute(text("UPDATE websites SET user_email = 'other-owner@example.com' WHERE id = :w"),
               {"w": second_website["id"]})
    db.commit()
    r = owner_client.post(f"/dashboard/website/{second_website['id']}/default-view",
                          data={"view": "country=SE"}, follow_redirects=False)
    assert r.status_code == 404
