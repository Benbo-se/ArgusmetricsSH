"""Raw rows out, all of them, as CSV or JSON (#226).

The export stopped at the 10,000 latest pageviews and knew nothing else. A
site that wants its own copy of its data, to keep or to load into something
else, needs every row and every kind: pageviews, custom events, goal
conversions and shop events.

Rows are read in batches by keyset, newest first, and written as they are
read, so memory stays flat however long the period. Each kind is one entry
in KINDS: the columns, how each is read, and which rows count. Pageviews
keep the columns, names and order the export always had, so a script
reading the old file by position reads the new one the same way.

The visitor hash goes into the CSV shortened, as it always did, and not into
the JSON. Nothing here has an address or anything else about a person.
"""
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Callable, Iterator, List, Optional, Sequence, Tuple

from sqlalchemy import tuple_
from sqlalchemy.orm import Session

from app.models.custom_event import CustomEvent
from app.models.ecommerce_event import EcommerceEvent
from app.models.goal import Goal, GoalConversion
from app.models.pageview import Pageview
from app.services.filters import counted
from app.utils.csv_safe import SafeWriter

#: Rows read from the database at a time.
BATCH = 2000


def _hash(value: Optional[str]) -> str:
    return (value or "")[:16] + "..." if value else ""


def _plain(value):
    """A value as JSON writes it: a decimal as a number, a time as ISO 8601."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


@dataclass(frozen=True)
class Column:
    csv: str
    json: Optional[str]  # None: not in the JSON
    read: Callable  # row -> value


@dataclass(frozen=True)
class Kind:
    name: str
    #: The model whose website_id, timestamp and id bound and order the rows.
    model: object
    #: What is selected; Column.read gets one of these tuples.
    select: Tuple
    columns: Sequence[Column]
    #: Extra conditions, given the website id.
    where: Callable = lambda website_id: ()
    #: Joins, for a kind that names something in another table.
    joins: Tuple = ()


def _c(csv, json_name, index, transform=lambda v: v):
    return Column(csv, json_name, lambda row: transform(row[index]))


PAGEVIEWS = Kind(
    name="pageviews",
    model=Pageview,
    select=(Pageview.timestamp, Pageview.path, Pageview.referrer, Pageview.country,
            Pageview.device_type, Pageview.browser, Pageview.visitor_hash,
            Pageview.browser_version, Pageview.os, Pageview.os_version,
            Pageview.language, Pageview.hostname, Pageview.id),
    # The names and the order the export has always had. New columns go last.
    columns=(
        _c("Timestamp", "timestamp", 0), _c("Path", "path", 1), _c("Referrer", "referrer", 2),
        _c("Country", "country", 3), _c("Device", "device", 4), _c("Browser", "browser", 5),
        Column("Visitor Hash", None, lambda r: _hash(r[6])),
        _c("Browser Version", "browser_version", 7), _c("OS", "os", 8),
        _c("OS Version", "os_version", 9), _c("Language", "language", 10),
        _c("Hostname", "hostname", 11),
    ),
    # The rows the dashboard counts, so the file adds up to it (#103).
    where=lambda website_id: (counted(website_id),),
)

EVENTS = Kind(
    name="events",
    model=CustomEvent,
    select=(CustomEvent.timestamp, CustomEvent.event_name, CustomEvent.properties,
            CustomEvent.path, CustomEvent.referrer, CustomEvent.country,
            CustomEvent.device_type, CustomEvent.browser, CustomEvent.visitor_hash,
            CustomEvent.id),
    columns=(
        _c("Timestamp", "timestamp", 0), _c("Event", "event_name", 1),
        Column("Properties", "properties",
               lambda r: r[2] if r[2] is not None else None),
        _c("Path", "path", 3), _c("Referrer", "referrer", 4), _c("Country", "country", 5),
        _c("Device", "device", 6), _c("Browser", "browser", 7),
        Column("Visitor Hash", None, lambda r: _hash(r[8])),
    ),
)

CONVERSIONS = Kind(
    name="conversions",
    model=GoalConversion,
    select=(GoalConversion.timestamp, GoalConversion.goal_id, Goal.name,
            GoalConversion.visitor_hash, GoalConversion.id),
    columns=(
        _c("Timestamp", "timestamp", 0), _c("Goal ID", "goal_id", 1), _c("Goal", "goal", 2),
        Column("Visitor Hash", None, lambda r: _hash(r[3])),
    ),
    joins=((Goal, Goal.id == GoalConversion.goal_id),),
)

ECOMMERCE = Kind(
    name="ecommerce",
    model=EcommerceEvent,
    select=(EcommerceEvent.timestamp, EcommerceEvent.event_type, EcommerceEvent.event_name,
            EcommerceEvent.transaction_id, EcommerceEvent.revenue, EcommerceEvent.currency,
            EcommerceEvent.tax, EcommerceEvent.shipping, EcommerceEvent.product_id,
            EcommerceEvent.product_name, EcommerceEvent.product_category,
            EcommerceEvent.quantity, EcommerceEvent.price, EcommerceEvent.country,
            EcommerceEvent.device_type, EcommerceEvent.utm_source, EcommerceEvent.utm_medium,
            EcommerceEvent.utm_campaign, EcommerceEvent.visitor_hash, EcommerceEvent.id),
    columns=(
        _c("Timestamp", "timestamp", 0), _c("Type", "event_type", 1), _c("Event", "event_name", 2),
        _c("Transaction", "transaction_id", 3), _c("Revenue", "revenue", 4),
        _c("Currency", "currency", 5), _c("Tax", "tax", 6), _c("Shipping", "shipping", 7),
        _c("Product ID", "product_id", 8), _c("Product", "product_name", 9),
        _c("Category", "product_category", 10), _c("Quantity", "quantity", 11),
        _c("Price", "price", 12), _c("Country", "country", 13), _c("Device", "device", 14),
        _c("UTM Source", "utm_source", 15), _c("UTM Medium", "utm_medium", 16),
        _c("UTM Campaign", "utm_campaign", 17),
        Column("Visitor Hash", None, lambda r: _hash(r[18])),
    ),
)

KINDS = {k.name: k for k in (PAGEVIEWS, EVENTS, CONVERSIONS, ECOMMERCE)}


def _query(db: Session, kind: Kind, website_id: int, start: datetime, end: datetime):
    model = kind.model
    query = db.query(*kind.select)
    for target, on in kind.joins:
        query = query.join(target, on)
    return query.filter(
        model.website_id == website_id,
        model.timestamp >= start,
        model.timestamp <= end,
        *kind.where(website_id),
    )


def count(db: Session, kind: Kind, website_id: int, start: datetime, end: datetime) -> int:
    return _query(db, kind, website_id, start, end).order_by(None).count()


def rows(db: Session, kind: Kind, website_id: int, start: datetime, end: datetime) -> Iterator[tuple]:
    """Every row of the kind in the period, newest first, BATCH at a time.

    Keyset on (timestamp, id): an offset would read every row before the
    batch again, and the last batches of a long export would take longest.
    """
    model = kind.model
    after = None
    while True:
        query = _query(db, kind, website_id, start, end)
        if after is not None:
            query = query.filter(tuple_(model.timestamp, model.id) < after)
        batch = query.order_by(model.timestamp.desc(), model.id.desc()).limit(BATCH).all()
        if not batch:
            return
        yield from batch
        last = batch[-1]
        after = (last[0], last[-1])
        if len(batch) < BATCH:
            return


class _Line:
    """A file object that hands back what was written to it."""

    def __init__(self):
        self.parts: List[str] = []

    def write(self, text):
        self.parts.append(text)

    def take(self) -> str:
        out = "".join(self.parts)
        self.parts = []
        return out


def csv_chunks(db: Session, kind: Kind, website_id: int, start: datetime, end: datetime) -> Iterator[str]:
    line = _Line()
    writer = SafeWriter(line)
    writer.writerow([c.csv for c in kind.columns])
    yield line.take()
    pending = 0
    for row in rows(db, kind, website_id, start, end):
        values = []
        for c in kind.columns:
            value = c.read(row)
            if isinstance(value, datetime):
                value = value.isoformat()
            elif isinstance(value, dict):
                value = json.dumps(value, ensure_ascii=False, sort_keys=True)
            values.append("" if value is None else value)
        writer.writerow(values)
        pending += 1
        if pending >= 500:
            yield line.take()
            pending = 0
    rest = line.take()
    if rest:
        yield rest


def json_chunks(db: Session, kind: Kind, website_id: int, start: datetime, end: datetime,
                total: int) -> Iterator[str]:
    """The document the JSON export has always been, written as it is read.

    For pageviews the keys are the ones it always had, total_pageviews and
    pageviews; every kind also says which it is and how many in `total`.
    """
    head = {
        "website_id": website_id,
        "kind": kind.name,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "total": total,
    }
    if kind is PAGEVIEWS:
        head["total_pageviews"] = total
    yield json.dumps(head)[:-1] + f', "{kind.name}": ['
    first = True
    buffer: List[str] = []
    for row in rows(db, kind, website_id, start, end):
        item = {c.json: _plain(c.read(row)) for c in kind.columns if c.json}
        buffer.append(("" if first else ",") + json.dumps(item, ensure_ascii=False))
        first = False
        if len(buffer) >= 500:
            yield "".join(buffer)
            buffer = []
    yield "".join(buffer) + "]}"
