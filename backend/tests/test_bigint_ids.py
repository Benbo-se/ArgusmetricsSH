"""Event ids do not run out at two billion rows (#201)."""
from sqlalchemy import text

TABLES = ("pageviews", "custom_events", "goal_conversions", "funnel_events", "ecommerce_events")


def test_event_ids_and_their_sequences_are_bigint(db):
    for table in TABLES:
        column = db.execute(text(
            "SELECT data_type FROM information_schema.columns"
            " WHERE table_name = :t AND column_name = 'id'"), {"t": table}).scalar()
        sequence = db.execute(text(
            "SELECT seqtypid::regtype::text FROM pg_sequence"
            " WHERE seqrelid = pg_get_serial_sequence(:t, 'id')::regclass"), {"t": table}).scalar()
        assert (table, column, sequence) == (table, "bigint", "bigint")


def test_a_pageview_past_the_old_limit_is_stored(db, website):
    db.execute(text("SELECT set_config('app.context', 'job', true)"))
    big = 2**31 + 5
    db.execute(text(
        "INSERT INTO pageviews (id, website_id, path, visitor_hash, timestamp)"
        " VALUES (:i, :w, '/', :h, now())"), {"i": big, "w": website["id"], "h": "x" * 64})
    assert db.execute(text("SELECT id FROM pageviews WHERE id = :i"), {"i": big}).scalar() == big
