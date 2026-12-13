"""Cross-tenant isolation: prove one customer cannot read another's rows.

This is the test that makes the row-level security rollout safe. Each table
that gains policies gets added to TENANT_TABLES below, and this catches a
policy that is missing, too permissive, or accidentally dropped.

The single most important thing about this file: **it must connect as a role
that is not the table owner**. Postgres never applies policies to a table's
owner, so the same assertions run as the owner would pass while proving
nothing at all. setup_module asserts that the role in use is neither the owner
nor a superuser nor BYPASSRLS, so this test fails loudly rather than
silently going green if that ever changes.

Run locally:
    RLS_TEST_DATABASE_URL=postgresql://argus_app:devapppassword@127.0.0.1:5432/argusmetrics \\
        pytest backend/tests/test_tenant_isolation.py -v
"""
import os
import uuid

import pytest
from app.config import pin_psycopg2
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError

# Tables carrying tenant data, added here as each one gains policies.
TENANT_TABLES = [
    "pageviews",
    "custom_events",
    "ecommerce_events",
    "goal_conversions",
    "funnel_events",
]

DB_URL = os.environ.get("RLS_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not DB_URL,
    reason="RLS_TEST_DATABASE_URL not set; must point at an unprivileged role",
)


@pytest.fixture(scope="module")
def engine():
    eng = create_engine(pin_psycopg2(DB_URL), future=True)
    with eng.connect() as conn:
        role, is_super, bypasses = conn.execute(
            text(
                "SELECT current_user,"
                "       (SELECT rolsuper FROM pg_roles WHERE rolname = current_user),"
                "       (SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user)"
            )
        ).one()

        # Without these, every assertion below would pass vacuously.
        assert not is_super, (
            f"{role} is a superuser, which bypasses row-level security. "
            "This test would pass without testing anything."
        )
        assert not bypasses, f"{role} has BYPASSRLS, so policies do not apply to it."
        for table in TENANT_TABLES:
            owner = conn.execute(
                text("SELECT tableowner FROM pg_tables WHERE tablename = :t"),
                {"t": table},
            ).scalar()
            assert owner != role, (
                f"{role} owns {table}; policies never apply to a table's owner, "
                "so this test would prove nothing."
            )
            enabled = conn.execute(
                text("SELECT relrowsecurity FROM pg_class WHERE relname = :t"),
                {"t": table},
            ).scalar()
            assert enabled, f"row-level security is not enabled on {table}"
    return eng


def _context(conn, context, user_email="", website_id=""):
    conn.execute(
        text(
            "SELECT set_config('app.context', :c, true),"
            "       set_config('app.user_email', :u, true),"
            "       set_config('app.website_id', :w, true)"
        ),
        {"c": context, "u": user_email, "w": str(website_id)},
    )


@pytest.fixture
def tenants(engine):
    """Two customers, each with their own website and one pageview.

    Created in the job context, which is the one allowed to write across
    tenants, then rolled back so the test leaves nothing behind.
    """
    conn = engine.connect()
    trans = conn.begin()
    _context(conn, "job")

    suffix = uuid.uuid4().hex[:8]
    made = {}
    for name in ("alice", "bob"):
        email = f"{name}-{suffix}@example.invalid"
        conn.execute(
            text("INSERT INTO users (email, is_verified, created_at) "
                 "VALUES (:e, true, now()) ON CONFLICT (email) DO NOTHING"),
            {"e": email},
        )
        website_id = conn.execute(
            text(
                # Every NOT NULL column without a default has to be listed, or
                # the fixture fails before it can test anything.
                "INSERT INTO websites (name, domain, user_email, tracking_code,"
                "                      verification_token, is_verified, is_active,"
                "                      email_reports_enabled, is_public,"
                "                      public_password_enabled, created_at) "
                "VALUES (:n, :d, :e, :tc, :vt, true, true, false, false, false, now()) "
                "RETURNING id"
            ),
            {
                "n": f"{name} site", "d": f"https://{name}-{suffix}.example.invalid",
                "e": email, "tc": f"{name[:2]}{suffix}", "vt": f"tok-{name}-{suffix}",
            },
        ).scalar()
        conn.execute(
            text("INSERT INTO pageviews (website_id, path, visitor_hash, timestamp) "
                 "VALUES (:w, :p, :h, now())"),
            {"w": website_id, "p": f"/{name}-secret", "h": f"hash-{name}-{suffix}"},
        )
        made[name] = {"email": email, "website_id": website_id, "path": f"/{name}-secret"}

    yield conn, made
    trans.rollback()
    conn.close()


@pytest.mark.parametrize("table", TENANT_TABLES)
def test_no_context_sees_nothing(tenants, table):
    """A request that declares no context must read nothing: fail closed."""
    conn, _ = tenants
    _context(conn, "")
    assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0


def test_owner_sees_only_their_own_rows(tenants):
    conn, made = tenants
    _context(conn, "user", user_email=made["alice"]["email"])
    paths = {r[0] for r in conn.execute(text("SELECT path FROM pageviews"))}
    assert made["alice"]["path"] in paths
    assert made["bob"]["path"] not in paths, "Alice can read Bob's pageviews"


def test_neither_tenant_can_read_the_other(tenants):
    conn, made = tenants
    for reader, other in (("alice", "bob"), ("bob", "alice")):
        _context(conn, "user", user_email=made[reader]["email"])
        rows = conn.execute(
            text("SELECT count(*) FROM pageviews WHERE website_id = :w"),
            {"w": made[other]["website_id"]},
        ).scalar()
        assert rows == 0, f"{reader} can read {other}'s rows"


def test_public_context_is_pinned_to_one_website(tenants):
    """A share link must expose its own website and no other."""
    conn, made = tenants
    _context(conn, "public", website_id=made["alice"]["website_id"])
    paths = {r[0] for r in conn.execute(text("SELECT path FROM pageviews"))}
    assert made["alice"]["path"] in paths
    assert made["bob"]["path"] not in paths, "a public link exposed another website"


def test_tracking_context_can_write_but_not_read(tenants):
    """The tracking endpoints take input from any visitor's browser."""
    conn, made = tenants
    _context(conn, "tracking", website_id=made["alice"]["website_id"])
    assert conn.execute(text("SELECT count(*) FROM pageviews")).scalar() == 0, \
        "the tracking context can read pageviews"
    conn.execute(
        text("INSERT INTO pageviews (website_id, path, visitor_hash, timestamp) "
             "VALUES (:w, '/tracked', 'h', now())"),
        {"w": made["alice"]["website_id"]},
    )


def test_tracking_cannot_write_to_another_website(tenants):
    """The gap the first version of these policies left open.

    The write policy checked only that the context was 'tracking', so a
    tracking request could insert against any customer's website. It now has
    to be the website the request resolved.
    """
    conn, made = tenants
    _context(conn, "tracking", website_id=made["alice"]["website_id"])

    conn.execute(
        text("INSERT INTO pageviews (website_id, path, visitor_hash, timestamp) "
             "VALUES (:w, '/mine', 'h', now())"),
        {"w": made["alice"]["website_id"]},
    )

    with pytest.raises(ProgrammingError) as caught:
        conn.execute(
            text("INSERT INTO pageviews (website_id, path, visitor_hash, timestamp) "
                 "VALUES (:w, '/theirs', 'h', now())"),
            {"w": made["bob"]["website_id"]},
        )

    assert "row-level security" in str(caught.value), (
        "the insert failed for some reason other than the policy"
    )
    conn.rollback()


def test_tracking_without_a_resolved_website_writes_nothing(tenants):
    """Skipping the tracking-code lookup must fail closed, not open."""
    conn, made = tenants
    _context(conn, "tracking")

    with pytest.raises(ProgrammingError):
        conn.execute(
            text("INSERT INTO pageviews (website_id, path, visitor_hash, timestamp) "
                 "VALUES (:w, '/no-context', 'h', now())"),
            {"w": made["alice"]["website_id"]},
        )
    conn.rollback()


def test_a_stranger_sees_nothing(tenants):
    conn, _ = tenants
    _context(conn, "user", user_email="nobody@example.invalid")
    assert conn.execute(text("SELECT count(*) FROM pageviews")).scalar() == 0


def _add_member(conn, website_id, user_email, status):
    conn.execute(
        text(
            "INSERT INTO website_members "
            "  (website_id, user_email, role, invited_at, status) "
            "VALUES (:w, :e, 'viewer', now(), CAST(:s AS memberstatus))"
        ),
        {"w": website_id, "e": user_email, "s": status},
    )


class TestConfigurationTables:
    """websites and website_members, which are not traffic and behave differently.

    A traffic table is written by the tracking context and read by nobody
    else. These two are read in every context, which is why they came last.
    """

    def test_a_stranger_sees_no_websites(self, tenants):
        conn, made = tenants
        _context(conn, "user", user_email="nobody@example.invalid")
        assert conn.execute(text("SELECT count(*) FROM websites")).scalar() == 0

    def test_neither_tenant_sees_the_other_s_website(self, tenants):
        conn, made = tenants
        for reader, other in (("alice", "bob"), ("bob", "alice")):
            _context(conn, "user", user_email=made[reader]["email"])
            rows = conn.execute(
                text("SELECT count(*) FROM websites WHERE id = :w"),
                {"w": made[other]["website_id"]},
            ).scalar()
            assert rows == 0, f"{reader} can see {other}'s website"

    def test_an_owner_sees_their_own_website(self, tenants):
        conn, made = tenants
        _context(conn, "user", user_email=made["alice"]["email"])
        rows = conn.execute(
            text("SELECT count(*) FROM websites WHERE id = :w"),
            {"w": made["alice"]["website_id"]},
        ).scalar()
        assert rows == 1

    def test_an_active_member_sees_the_shared_website(self, tenants):
        conn, made = tenants
        _add_member(conn, made["alice"]["website_id"], made["bob"]["email"], "active")
        _context(conn, "user", user_email=made["bob"]["email"])
        rows = conn.execute(
            text("SELECT count(*) FROM websites WHERE id = :w"),
            {"w": made["alice"]["website_id"]},
        ).scalar()
        assert rows == 1, "an active member cannot see the website shared with them"

    @pytest.mark.parametrize("status", ["pending", "revoked"])
    def test_an_inactive_member_sees_no_website(self, tenants, status):
        conn, made = tenants
        _add_member(conn, made["alice"]["website_id"], made["bob"]["email"], status)
        _context(conn, "user", user_email=made["bob"]["email"])
        rows = conn.execute(
            text("SELECT count(*) FROM websites WHERE id = :w"),
            {"w": made["alice"]["website_id"]},
        ).scalar()
        assert rows == 0, f"a {status} member can see the website"

    def test_the_tracking_context_cannot_read_websites(self, tenants):
        """The whole reason the resolver functions exist.

        Tracking is unauthenticated and takes a code from a visitor's browser.
        It resolves that code through a SECURITY DEFINER function, so it needs
        no read access here, and a websites row carries verification_token,
        public_share_token and public_password_hash.
        """
        conn, _ = tenants
        _context(conn, "tracking")
        assert conn.execute(text("SELECT count(*) FROM websites")).scalar() == 0

    def test_a_member_list_is_visible_to_the_owner_and_the_member_only(self, tenants):
        conn, made = tenants
        _add_member(conn, made["alice"]["website_id"], made["bob"]["email"], "active")

        _context(conn, "user", user_email=made["alice"]["email"])
        assert conn.execute(
            text("SELECT count(*) FROM website_members WHERE website_id = :w"),
            {"w": made["alice"]["website_id"]},
        ).scalar() == 1, "the owner cannot see their own team"

        _context(conn, "user", user_email=made["bob"]["email"])
        assert conn.execute(
            text("SELECT count(*) FROM website_members WHERE website_id = :w"),
            {"w": made["alice"]["website_id"]},
        ).scalar() == 1, "a member cannot see their own membership"

        _context(conn, "user", user_email="nobody@example.invalid")
        assert conn.execute(
            text("SELECT count(*) FROM website_members WHERE website_id = :w"),
            {"w": made["alice"]["website_id"]},
        ).scalar() == 0, "a stranger can read someone's team list"

    def _make_token(self, conn, website_id):
        conn.execute(
            text(
                "INSERT INTO api_tokens (website_id, name, token, created_at) "
                "VALUES (:w, 'tok', :t, now())"
            ),
            {"w": website_id, "t": f"hash-{uuid.uuid4().hex}"},
        )

    def _make_alert_settings(self, conn, website_id, email):
        conn.execute(
            text(
                "INSERT INTO alert_settings "
                "  (website_id, spike_threshold, email_enabled, alert_email) "
                "VALUES (:w, 2.0, true, :e)"
            ),
            {"w": website_id, "e": email},
        )

    def test_api_tokens_do_not_cross_tenants(self, tenants):
        """A token unlocks a website's data, so it must not even be listed."""
        conn, made = tenants
        _context(conn, "job")
        self._make_token(conn, made["alice"]["website_id"])

        _context(conn, "user", user_email=made["bob"]["email"])
        assert conn.execute(
            text("SELECT count(*) FROM api_tokens WHERE website_id = :w"),
            {"w": made["alice"]["website_id"]},
        ).scalar() == 0, "Bob can see Alice's API tokens"

        _context(conn, "user", user_email=made["alice"]["email"])
        assert conn.execute(
            text("SELECT count(*) FROM api_tokens WHERE website_id = :w"),
            {"w": made["alice"]["website_id"]},
        ).scalar() == 1, "the owner cannot see their own tokens"

    def test_a_member_may_list_tokens_but_not_mint_them(self, tenants):
        """Matches the routes: listing takes any role, creating takes owner."""
        conn, made = tenants
        _context(conn, "job")
        self._make_token(conn, made["alice"]["website_id"])
        _add_member(conn, made["alice"]["website_id"], made["bob"]["email"], "active")

        _context(conn, "user", user_email=made["bob"]["email"])
        assert conn.execute(
            text("SELECT count(*) FROM api_tokens WHERE website_id = :w"),
            {"w": made["alice"]["website_id"]},
        ).scalar() == 1, "an active member cannot list tokens"

        with pytest.raises(Exception):
            self._make_token(conn, made["alice"]["website_id"])

    def test_alert_settings_do_not_cross_tenants(self, tenants):
        conn, made = tenants
        _context(conn, "job")
        self._make_alert_settings(
            conn, made["alice"]["website_id"], made["alice"]["email"]
        )

        _context(conn, "user", user_email=made["bob"]["email"])
        assert conn.execute(
            text("SELECT count(*) FROM alert_settings WHERE website_id = :w"),
            {"w": made["alice"]["website_id"]},
        ).scalar() == 0, "Bob can read Alice's alert settings"

    def test_a_viewer_cannot_change_alert_settings(self, tenants):
        """Viewers read settings; only owners and admins change them."""
        conn, made = tenants
        _context(conn, "job")
        self._make_alert_settings(
            conn, made["alice"]["website_id"], made["alice"]["email"]
        )
        _add_member(conn, made["alice"]["website_id"], made["bob"]["email"], "active")

        _context(conn, "user", user_email=made["bob"]["email"])
        assert conn.execute(
            text("SELECT count(*) FROM alert_settings WHERE website_id = :w"),
            {"w": made["alice"]["website_id"]},
        ).scalar() == 1, "a viewer cannot read the settings they are allowed to see"

        updated = conn.execute(
            text(
                "UPDATE alert_settings SET spike_threshold = 99 "
                "WHERE website_id = :w"
            ),
            {"w": made["alice"]["website_id"]},
        ).rowcount
        assert updated == 0, "a viewer changed the alert threshold"

    def _make_goal(self, conn, website_id, event_name="signup"):
        conn.execute(
            text(
                "INSERT INTO goals (website_id, name, event_name, created_at) "
                "VALUES (:w, 'g', :e, now())"
            ),
            {"w": website_id, "e": event_name},
        )

    def test_goals_do_not_cross_tenants(self, tenants):
        conn, made = tenants
        _context(conn, "job")
        self._make_goal(conn, made["alice"]["website_id"], "alice-goal")

        _context(conn, "user", user_email=made["bob"]["email"])
        assert conn.execute(
            text("SELECT count(*) FROM goals WHERE event_name = 'alice-goal'")
        ).scalar() == 0, "Bob can read Alice's goals"

        _context(conn, "user", user_email=made["alice"]["email"])
        assert conn.execute(
            text("SELECT count(*) FROM goals WHERE event_name = 'alice-goal'")
        ).scalar() == 1, "the owner cannot read their own goal"

    def test_tracking_reads_only_the_website_it_resolved(self, tenants):
        """The reason these two tables came last.

        The tracking path must read this configuration to know what counts as
        a conversion. Scoping the tracking context to one website is what
        makes that possible without exposing every tenant's goals.
        """
        conn, made = tenants
        _context(conn, "job")
        self._make_goal(conn, made["alice"]["website_id"], "alice-goal")
        self._make_goal(conn, made["bob"]["website_id"], "bob-goal")

        _context(conn, "tracking", website_id=made["alice"]["website_id"])
        names = {r[0] for r in conn.execute(text("SELECT event_name FROM goals"))}

        assert "alice-goal" in names, "tracking cannot read the goals it needs"
        assert "bob-goal" not in names, "tracking can read another tenant's goals"

    def test_tracking_cannot_change_a_goal(self, tenants):
        """Goals are configuration. People create them, the tracker never does."""
        conn, made = tenants
        _context(conn, "job")
        self._make_goal(conn, made["alice"]["website_id"], "alice-goal")

        _context(conn, "tracking", website_id=made["alice"]["website_id"])
        assert conn.execute(
            text("UPDATE goals SET name = 'hijacked' WHERE event_name = 'alice-goal'")
        ).rowcount == 0, "the tracking context changed a goal"

    def test_a_pageview_reaches_only_its_own_websites_page_goals(self, tenants):
        """A goal can be a page, and the tracker records it as it records the
        pageview (#208): one INSERT ... SELECT over the goals it may read.

        Run as the production role on purpose. As the table owner this passes
        whatever the policies say, and what it has to prove is that the
        tracking context can do it at all, and only for the website it
        resolved.
        """
        from app.services.goals_service import record_page_goals

        conn, made = tenants
        _context(conn, "job")
        for who in ("alice", "bob"):
            conn.execute(
                text(
                    "INSERT INTO goals (website_id, name, path_pattern, created_at) "
                    "VALUES (:w, :n, '/thanks*', now())"
                ),
                {"w": made[who]["website_id"], "n": f"{who}-page-goal"},
            )

        _context(conn, "tracking", website_id=made["alice"]["website_id"])
        assert record_page_goals(conn, made["alice"]["website_id"], "/thanks?o=1", "v" * 64) == 1, (
            "the tracking context cannot record a page goal for its own website"
        )
        assert record_page_goals(conn, made["bob"]["website_id"], "/thanks", "v" * 64) == 0, (
            "the tracking context recorded a page goal for another website"
        )

        _context(conn, "job")
        reached = {
            r[0]
            for r in conn.execute(
                text(
                    "SELECT g.name FROM goal_conversions c JOIN goals g ON g.id = c.goal_id"
                    " WHERE g.name LIKE '%-page-goal'"
                )
            )
        }
        assert reached == {"alice-page-goal"}

    def test_a_viewer_cannot_create_a_goal(self, tenants):
        """Reading takes any role, writing takes owner or admin."""
        conn, made = tenants
        _add_member(conn, made["alice"]["website_id"], made["bob"]["email"], "active")

        _context(conn, "user", user_email=made["bob"]["email"])
        with pytest.raises(ProgrammingError) as caught:
            self._make_goal(conn, made["alice"]["website_id"], "sneaky")

        assert "row-level security" in str(caught.value)
        conn.rollback()

    def test_no_context_reads_neither_table(self, tenants):
        """Fail closed: a request that declares nothing sees nothing."""
        conn, _ = tenants
        _context(conn, "")
        assert conn.execute(text("SELECT count(*) FROM websites")).scalar() == 0
        assert conn.execute(text("SELECT count(*) FROM website_members")).scalar() == 0




@pytest.mark.parametrize("status", ["pending", "revoked"])
def test_a_member_who_is_not_active_reads_nothing(tenants, status):
    """Membership alone is not access. The status decides.

    The application requires status ACTIVE everywhere it checks a role, so a
    policy that accepts any membership row is more permissive than the code
    above it. That matters most for 'revoked', which is the case where someone
    has deliberately had their access taken away, and where the database
    refusing is the whole point of having policies at all.
    """
    conn, made = tenants
    _add_member(conn, made["alice"]["website_id"], made["bob"]["email"], status)

    _context(conn, "user", user_email=made["bob"]["email"])
    paths = {r[0] for r in conn.execute(text("SELECT path FROM pageviews"))}

    assert made["alice"]["path"] not in paths, (
        f"a {status} member can read the website's pageviews"
    )


def test_an_active_member_reads_the_shared_website(tenants):
    """The other half: sharing has to keep working."""
    conn, made = tenants
    _add_member(conn, made["alice"]["website_id"], made["bob"]["email"], "active")

    _context(conn, "user", user_email=made["bob"]["email"])
    paths = {r[0] for r in conn.execute(text("SELECT path FROM pageviews"))}

    assert made["alice"]["path"] in paths, "an active member lost access"


class TestAnnotations:
    """Notes on the traffic graph (#220): the team reads, owner and admin
    write, and nobody without a session reads them at all.

    Unlike goals, there is no policy for the tracking context or for a public
    share link, so both read nothing. A note is the team's working note.
    """

    def _make_note(self, conn, website_id, note="launch"):
        return conn.execute(
            text(
                "INSERT INTO annotations (website_id, day, note) "
                "VALUES (:w, DATE '2026-03-04', :n) RETURNING id"
            ),
            {"w": website_id, "n": note},
        ).scalar()

    def _notes(self, conn):
        return {r[0] for r in conn.execute(text("SELECT note FROM annotations"))}

    def _refused(self, conn, statement, params):
        """Run a write that a policy must refuse, inside a savepoint so the
        fixture's rows survive and the test can look at them afterwards."""
        savepoint = conn.begin_nested()
        with pytest.raises(ProgrammingError) as caught:
            conn.execute(text(statement), params)
        savepoint.rollback()
        assert "row-level security" in str(caught.value), (
            "the write failed for some reason other than the policy"
        )

    def test_the_table_is_policied_and_not_owned_by_this_role(self, engine):
        """The same guard the module applies to TENANT_TABLES: as the owner,
        or with row-level security off, everything below passes vacuously."""
        with engine.connect() as conn:
            owner, enabled = conn.execute(
                text(
                    "SELECT t.tableowner, c.relrowsecurity FROM pg_tables t "
                    "JOIN pg_class c ON c.relname = t.tablename "
                    "WHERE t.tablename = 'annotations'"
                )
            ).one()
            role = conn.execute(text("SELECT current_user")).scalar()
        assert enabled, "row-level security is not enabled on annotations"
        assert owner != role, f"{role} owns annotations; policies do not apply to it"

    def test_notes_do_not_cross_tenants(self, tenants):
        conn, made = tenants
        _context(conn, "job")
        self._make_note(conn, made["alice"]["website_id"], "alice-note")
        self._make_note(conn, made["bob"]["website_id"], "bob-note")

        _context(conn, "user", user_email=made["bob"]["email"])
        assert self._notes(conn) == {"bob-note"}, "Bob reads something other than his own notes"

        _context(conn, "user", user_email=made["alice"]["email"])
        assert self._notes(conn) == {"alice-note"}, "Alice reads something other than her own notes"

    def test_the_owner_writes_their_own(self, tenants):
        conn, made = tenants
        _context(conn, "user", user_email=made["alice"]["email"])
        note_id = self._make_note(conn, made["alice"]["website_id"], "mine")
        assert conn.execute(
            text("UPDATE annotations SET note = 'edited' WHERE id = :i"), {"i": note_id}
        ).rowcount == 1
        assert conn.execute(
            text("DELETE FROM annotations WHERE id = :i"), {"i": note_id}
        ).rowcount == 1

    def test_a_tenant_cannot_write_on_another_tenants_website(self, tenants):
        conn, made = tenants
        _context(conn, "job")
        note_id = self._make_note(conn, made["alice"]["website_id"], "alice-note")

        _context(conn, "user", user_email=made["bob"]["email"])
        self._refused(
            conn,
            "INSERT INTO annotations (website_id, day, note) VALUES (:w, DATE '2026-03-04', 'x')",
            {"w": made["alice"]["website_id"]},
        )
        assert conn.execute(
            text("UPDATE annotations SET note = 'hijacked' WHERE id = :i"), {"i": note_id}
        ).rowcount == 0, "Bob changed Alice's note"
        assert conn.execute(
            text("DELETE FROM annotations WHERE id = :i"), {"i": note_id}
        ).rowcount == 0, "Bob deleted Alice's note"

        _context(conn, "job")
        assert conn.execute(
            text("SELECT note FROM annotations WHERE id = :i"), {"i": note_id}
        ).scalar() == "alice-note"

    def test_a_note_cannot_be_moved_onto_another_tenants_website(self, tenants):
        """UPDATE's WITH CHECK looks at the row as it would become.

        Bob is a viewer of Alice's website on purpose. Without that the read
        policy refuses the moved row before the write policy is asked, and
        this passed with WITH CHECK (true). A viewer may read the row where
        it lands, so only the check on the new row stands in the way.
        """
        conn, made = tenants
        _context(conn, "job")
        _add_member(conn, made["alice"]["website_id"], made["bob"]["email"], "active")

        _context(conn, "user", user_email=made["bob"]["email"])
        note_id = self._make_note(conn, made["bob"]["website_id"], "planted")

        self._refused(
            conn,
            "UPDATE annotations SET website_id = :w WHERE id = :i",
            {"w": made["alice"]["website_id"], "i": note_id},
        )

    def test_a_viewer_reads_and_cannot_write(self, tenants):
        conn, made = tenants
        _context(conn, "job")
        note_id = self._make_note(conn, made["alice"]["website_id"], "alice-note")
        _add_member(conn, made["alice"]["website_id"], made["bob"]["email"], "active")

        _context(conn, "user", user_email=made["bob"]["email"])
        assert "alice-note" in self._notes(conn), "a viewer cannot read the team's notes"
        self._refused(
            conn,
            "INSERT INTO annotations (website_id, day, note) VALUES (:w, DATE '2026-03-04', 'x')",
            {"w": made["alice"]["website_id"]},
        )
        assert conn.execute(
            text("UPDATE annotations SET note = 'hijacked' WHERE id = :i"), {"i": note_id}
        ).rowcount == 0, "a viewer changed a note"
        assert conn.execute(
            text("DELETE FROM annotations WHERE id = :i"), {"i": note_id}
        ).rowcount == 0, "a viewer deleted a note"

    def test_an_admin_writes(self, tenants):
        """The other half: the write policies must let the right people in."""
        conn, made = tenants
        _context(conn, "job")
        _add_member(conn, made["alice"]["website_id"], made["bob"]["email"], "active")
        conn.execute(
            text("UPDATE website_members SET role = 'admin' WHERE website_id = :w AND user_email = :e"),
            {"w": made["alice"]["website_id"], "e": made["bob"]["email"]},
        )

        _context(conn, "user", user_email=made["bob"]["email"])
        note_id = self._make_note(conn, made["alice"]["website_id"], "by the admin")
        assert conn.execute(
            text("UPDATE annotations SET note = 'edited' WHERE id = :i"), {"i": note_id}
        ).rowcount == 1, "an admin could not change a note"
        assert conn.execute(
            text("DELETE FROM annotations WHERE id = :i"), {"i": note_id}
        ).rowcount == 1, "an admin could not delete a note"

    @pytest.mark.parametrize("status", ["pending", "revoked"])
    def test_a_member_who_is_not_active_reads_nothing(self, tenants, status):
        conn, made = tenants
        _context(conn, "job")
        self._make_note(conn, made["alice"]["website_id"], "alice-note")
        _add_member(conn, made["alice"]["website_id"], made["bob"]["email"], status)

        _context(conn, "user", user_email=made["bob"]["email"])
        assert "alice-note" not in self._notes(conn), f"a {status} member reads the notes"

    @pytest.mark.parametrize("context", ["public", "tracking", ""])
    def test_no_one_without_a_session_reads_or_writes(self, tenants, context):
        """A share link shows the numbers and not the notes, the tracking
        script has no use for them, and no context at all fails closed. All
        three even when pinned to the very website the note is on."""
        conn, made = tenants
        _context(conn, "job")
        note_id = self._make_note(conn, made["alice"]["website_id"], "alice-note")

        _context(conn, context, website_id=made["alice"]["website_id"])
        assert self._notes(conn) == set(), f"the {context or 'empty'} context reads notes"
        self._refused(
            conn,
            "INSERT INTO annotations (website_id, day, note) VALUES (:w, DATE '2026-03-04', 'x')",
            {"w": made["alice"]["website_id"]},
        )
        assert conn.execute(
            text("DELETE FROM annotations WHERE id = :i"), {"i": note_id}
        ).rowcount == 0


class TestBlockRules:
    """Blocking rules (#221): the team reads, owner and admin write.

    The tracking context has no policy on the table. It gets a website's
    rules from argus_resolve_tracking_code and moves a rule's counter through
    argus_note_block_hit, and can do nothing else to them.
    """

    def _make_rule(self, conn, website_id, value="SE"):
        return conn.execute(
            text(
                "INSERT INTO block_rules (website_id, kind, value) "
                "VALUES (:w, 'country', :v) RETURNING id"
            ),
            {"w": website_id, "v": value},
        ).scalar()

    def _values(self, conn):
        return {r[0] for r in conn.execute(text("SELECT value FROM block_rules"))}

    def _refused(self, conn, statement, params):
        savepoint = conn.begin_nested()
        with pytest.raises(ProgrammingError) as caught:
            conn.execute(text(statement), params)
        savepoint.rollback()
        assert "row-level security" in str(caught.value), (
            "the write failed for some reason other than the policy"
        )

    def test_the_table_is_policied_and_not_owned_by_this_role(self, engine):
        with engine.connect() as conn:
            owner, enabled = conn.execute(
                text(
                    "SELECT t.tableowner, c.relrowsecurity FROM pg_tables t "
                    "JOIN pg_class c ON c.relname = t.tablename "
                    "WHERE t.tablename = 'block_rules'"
                )
            ).one()
            role = conn.execute(text("SELECT current_user")).scalar()
        assert enabled, "row-level security is not enabled on block_rules"
        assert owner != role, f"{role} owns block_rules; policies do not apply to it"

    def test_rules_do_not_cross_tenants(self, tenants):
        conn, made = tenants
        _context(conn, "job")
        self._make_rule(conn, made["alice"]["website_id"], "SE")
        self._make_rule(conn, made["bob"]["website_id"], "NO")

        _context(conn, "user", user_email=made["bob"]["email"])
        assert self._values(conn) == {"NO"}, "Bob reads something other than his own rules"

        _context(conn, "user", user_email=made["alice"]["email"])
        assert self._values(conn) == {"SE"}, "Alice reads something other than her own rules"

    def test_a_tenant_cannot_write_on_another_tenants_website(self, tenants):
        conn, made = tenants
        _context(conn, "job")
        rule_id = self._make_rule(conn, made["alice"]["website_id"])

        _context(conn, "user", user_email=made["bob"]["email"])
        self._refused(
            conn,
            "INSERT INTO block_rules (website_id, kind, value) VALUES (:w, 'country', 'DK')",
            {"w": made["alice"]["website_id"]},
        )
        assert conn.execute(
            text("DELETE FROM block_rules WHERE id = :i"), {"i": rule_id}
        ).rowcount == 0, "Bob deleted Alice's rule"

    def test_a_viewer_reads_and_cannot_write(self, tenants):
        conn, made = tenants
        _context(conn, "job")
        rule_id = self._make_rule(conn, made["alice"]["website_id"])
        _add_member(conn, made["alice"]["website_id"], made["bob"]["email"], "active")

        _context(conn, "user", user_email=made["bob"]["email"])
        assert "SE" in self._values(conn), "a viewer cannot read the website's rules"
        self._refused(
            conn,
            "INSERT INTO block_rules (website_id, kind, value) VALUES (:w, 'country', 'DK')",
            {"w": made["alice"]["website_id"]},
        )
        assert conn.execute(
            text("DELETE FROM block_rules WHERE id = :i"), {"i": rule_id}
        ).rowcount == 0, "a viewer deleted a rule"

    def test_nobody_changes_a_rule_in_place(self, tenants):
        """There is no UPDATE policy for a user: a rule is deleted and made
        again, so its count never describes a value it did not have."""
        conn, made = tenants
        _context(conn, "user", user_email=made["alice"]["email"])
        rule_id = self._make_rule(conn, made["alice"]["website_id"])
        assert conn.execute(
            text("UPDATE block_rules SET value = 'NO', hits = 99 WHERE id = :i"),
            {"i": rule_id},
        ).rowcount == 0

    def test_the_tracking_context_reads_no_rule_and_gets_its_own_from_the_resolver(self, tenants):
        conn, made = tenants
        _context(conn, "job")
        mine = self._make_rule(conn, made["alice"]["website_id"], "SE")
        self._make_rule(conn, made["bob"]["website_id"], "NO")
        code = conn.execute(
            text("SELECT tracking_code FROM websites WHERE id = :w"),
            {"w": made["alice"]["website_id"]},
        ).scalar()

        _context(conn, "tracking", website_id=made["alice"]["website_id"])
        assert self._values(conn) == set(), "the tracking context reads the table"
        rules = conn.execute(
            text("SELECT block_rules FROM argus_resolve_tracking_code(:c)"), {"c": code}
        ).scalar()
        assert rules == [[mine, "country", "SE"]]

    def test_a_hit_is_counted_only_on_the_rules_own_website(self, tenants):
        conn, made = tenants
        _context(conn, "job")
        rule_id = self._make_rule(conn, made["alice"]["website_id"])

        _context(conn, "tracking", website_id=made["bob"]["website_id"])
        conn.execute(
            text("SELECT argus_note_block_hit(:r, :w)"),
            {"r": rule_id, "w": made["bob"]["website_id"]},
        )
        _context(conn, "tracking", website_id=made["alice"]["website_id"])
        conn.execute(
            text("SELECT argus_note_block_hit(:r, :w)"),
            {"r": rule_id, "w": made["alice"]["website_id"]},
        )

        _context(conn, "job")
        assert conn.execute(
            text("SELECT hits FROM block_rules WHERE id = :i"), {"i": rule_id}
        ).scalar() == 1


class TestWebVitals:
    """Page speed (#228): the tracking context may add a row and not read
    one, the team reads its own websites' rows and nobody else's."""

    def _add(self, conn, website_id, path):
        conn.execute(
            text("INSERT INTO web_vitals (website_id, path, lcp_ms) VALUES (:w, :p, 1000)"),
            {"w": website_id, "p": path},
        )

    def _paths(self, conn):
        return {r[0] for r in conn.execute(text("SELECT path FROM web_vitals"))}

    def test_the_table_is_policied_and_not_owned_by_this_role(self, engine):
        with engine.connect() as conn:
            owner, enabled = conn.execute(
                text(
                    "SELECT t.tableowner, c.relrowsecurity FROM pg_tables t "
                    "JOIN pg_class c ON c.relname = t.tablename "
                    "WHERE t.tablename = 'web_vitals'"
                )
            ).one()
            role = conn.execute(text("SELECT current_user")).scalar()
        assert enabled, "row-level security is not enabled on web_vitals"
        assert owner != role, f"{role} owns web_vitals; policies do not apply to it"

    def test_tracking_writes_and_cannot_read(self, tenants):
        conn, made = tenants
        _context(conn, "tracking")
        self._add(conn, made["alice"]["website_id"], "/from-the-tracker")
        assert self._paths(conn) == set(), "the tracking context reads page speed"

    def test_rows_do_not_cross_tenants(self, tenants):
        conn, made = tenants
        _context(conn, "job")
        self._add(conn, made["alice"]["website_id"], "/alice")
        self._add(conn, made["bob"]["website_id"], "/bob")

        _context(conn, "user", user_email=made["bob"]["email"])
        assert self._paths(conn) == {"/bob"}

        _context(conn, "user", user_email=made["alice"]["email"])
        assert self._paths(conn) == {"/alice"}


class TestAccountTokens:
    """Account tokens (#212): a person sees, makes and revokes only their
    own, and the resolver answers before any context exists."""

    def _add(self, conn, email, name):
        conn.execute(
            text("INSERT INTO account_tokens (user_email, name, token) VALUES (:e, :n, :t)"),
            {"e": email, "n": name, "t": f"hash-{name}"},
        )

    def _names(self, conn):
        return {r[0] for r in conn.execute(text("SELECT name FROM account_tokens"))}

    def test_the_table_is_policied_and_not_owned_by_this_role(self, engine):
        with engine.connect() as conn:
            owner, enabled = conn.execute(
                text(
                    "SELECT t.tableowner, c.relrowsecurity FROM pg_tables t "
                    "JOIN pg_class c ON c.relname = t.tablename "
                    "WHERE t.tablename = 'account_tokens'"
                )
            ).one()
            role = conn.execute(text("SELECT current_user")).scalar()
        assert enabled, "row-level security is not enabled on account_tokens"
        assert owner != role, f"{role} owns account_tokens; policies do not apply to it"

    def test_tokens_do_not_cross_people(self, tenants):
        conn, made = tenants
        alice, bob = made["alice"]["email"], made["bob"]["email"]
        _context(conn, "user", user_email=alice)
        self._add(conn, alice, "alice-grafana")
        _context(conn, "user", user_email=bob)
        self._add(conn, bob, "bob-sheet")
        assert self._names(conn) == {"bob-sheet"}
        conn.execute(text("DELETE FROM account_tokens"))
        _context(conn, "user", user_email=alice)
        assert self._names(conn) == {"alice-grafana"}, "bob deleted alice's token"

    def test_nobody_makes_a_token_for_someone_else(self, tenants):
        conn, made = tenants
        _context(conn, "user", user_email=made["bob"]["email"])
        with pytest.raises(Exception):
            with conn.begin_nested():
                self._add(conn, made["alice"]["email"], "planted")

    def test_the_resolver_needs_no_context(self, tenants):
        conn, made = tenants
        _context(conn, "user", user_email=made["alice"]["email"])
        self._add(conn, made["alice"]["email"], "resolved")
        _context(conn, "tracking")
        assert conn.execute(text("SELECT argus_resolve_account_token('hash-resolved')")).scalar() \
            == made["alice"]["email"]
        assert self._names(conn) == set()


class TestEcommerceItems:
    """Order lines (#181): the tracking context adds lines for its own
    website and reads none, the team reads its own websites' lines."""

    def _add(self, conn, website_id, name):
        conn.execute(
            text("INSERT INTO ecommerce_items (website_id, transaction_id, product_name, price,"
                 " currency, visitor_hash) VALUES (:w, 'o-1', :n, 10, 'SEK', :h)"),
            {"w": website_id, "n": name, "h": "v" * 64},
        )

    def _names(self, conn):
        return {r[0] for r in conn.execute(text("SELECT product_name FROM ecommerce_items"))}

    def test_the_table_is_policied_and_not_owned_by_this_role(self, engine):
        with engine.connect() as conn:
            owner, enabled = conn.execute(
                text(
                    "SELECT t.tableowner, c.relrowsecurity FROM pg_tables t "
                    "JOIN pg_class c ON c.relname = t.tablename "
                    "WHERE t.tablename = 'ecommerce_items'"
                )
            ).one()
            role = conn.execute(text("SELECT current_user")).scalar()
        assert enabled, "row-level security is not enabled on ecommerce_items"
        assert owner != role, f"{role} owns ecommerce_items; policies do not apply to it"

    def test_tracking_writes_its_own_site_and_reads_nothing(self, tenants):
        conn, made = tenants
        alice_site = made["alice"]["website_id"]
        _context(conn, "tracking", website_id=str(alice_site))
        self._add(conn, alice_site, "from-the-shop")
        assert self._names(conn) == set(), "the tracking context reads order lines"
        with pytest.raises(Exception):
            with conn.begin_nested():
                self._add(conn, made["bob"]["website_id"], "into-bobs-shop")

    def test_lines_do_not_cross_tenants(self, tenants):
        conn, made = tenants
        _context(conn, "job")
        self._add(conn, made["alice"]["website_id"], "alice-mug")
        self._add(conn, made["bob"]["website_id"], "bob-beans")
        _context(conn, "user", user_email=made["alice"]["email"])
        assert self._names(conn) == {"alice-mug"}
        _context(conn, "user", user_email=made["bob"]["email"])
        assert self._names(conn) == {"bob-beans"}
