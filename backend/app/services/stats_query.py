"""The query API: choose the metrics, cut by a dimension, filter (#212).

The stats endpoint answers with one fixed package. Grafana, Looker Studio, a
spreadsheet or an assistant want to ask their own question: pageviews per
country for last month, bounce rate per day, visitors per campaign where the
page contains /blog. This answers that, from the same pageviews and the same
rules as the dashboard:

  - the counted rows only, so hosting traffic is out as it is on the page
  - filters read from the query string by FilterSet, the dashboard's own
  - a visit is the dashboard's visit: a visitor's pageviews split at gaps of
    VISIT_TIMEOUT_SECONDS, and a filter picks the visits that touch it

A visit belongs to the dimension value of its first pageview, which is what
"bounce rate per source" or "visits per landing page" means everywhere else.
A visitor is a daily hash, so visitors over several days are visitor-days,
exactly as the dashboard counts them.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, List, Optional, Sequence

from sqlalchemy import and_, case, distinct, func, literal, select
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.orm import Session

from app.models.pageview import Pageview
from app.services.analytics_query_service import VISIT_TIMEOUT_SECONDS
from app.services.filters import PAGE_PATH, FilterSet, counted
from app.services.traffic_sources import source_sql
from app.utils.date_helpers import sql_local_day, sql_local_hour

#: The metrics there are. The first two are counts of pageviews; the rest are
#: measured on visits.
PAGEVIEW_METRICS = ("visitors", "pageviews")
VISIT_METRICS = ("visits", "bounce_rate", "visit_duration", "views_per_visit")
METRICS = PAGEVIEW_METRICS + VISIT_METRICS

#: The most rows one request returns.
MAX_LIMIT = 1000


class QueryError(ValueError):
    """A question this API cannot answer, in a sentence for whoever asked."""


@dataclass(frozen=True)
class Dimension:
    name: str
    #: SQL for the value, given the website's time zone.
    column: Callable[[str], object]
    #: How a value is written in the answer.
    write: Callable = lambda v: v


DIMENSIONS: Dict[str, Dimension] = {d.name: d for d in (
    Dimension("date", lambda tz: sql_local_day(Pageview.timestamp, tz), lambda v: v.isoformat()),
    Dimension("hour", lambda tz: sql_local_hour(Pageview.timestamp, tz), lambda v: v.isoformat()),
    Dimension("page", lambda tz: PAGE_PATH),
    Dimension("referrer", lambda tz: Pageview.referrer),
    Dimension("source", lambda tz: source_sql(Pageview.referrer)),
    Dimension("country", lambda tz: Pageview.country),
    Dimension("device", lambda tz: Pageview.device_type),
    Dimension("browser", lambda tz: Pageview.browser),
    Dimension("os", lambda tz: Pageview.os),
    Dimension("language", lambda tz: Pageview.language),
    Dimension("hostname", lambda tz: Pageview.hostname),
    Dimension("utm_source", lambda tz: Pageview.utm_source),
    Dimension("utm_medium", lambda tz: Pageview.utm_medium),
    Dimension("utm_campaign", lambda tz: Pageview.utm_campaign),
    Dimension("utm_content", lambda tz: Pageview.utm_content),
    Dimension("utm_term", lambda tz: Pageview.utm_term),
)}


def parse_metrics(raw: Optional[str]) -> List[str]:
    names = [m.strip() for m in (raw or "visitors,pageviews").split(",") if m.strip()]
    unknown = [m for m in names if m not in METRICS]
    if unknown:
        raise QueryError(
            f"Unknown metric {unknown[0]!r}. The metrics are: {', '.join(METRICS)}"
        )
    if not names:
        raise QueryError("Ask for at least one metric")
    # Each once, in the order asked.
    return list(dict.fromkeys(names))


def parse_dimension(raw: Optional[str]) -> Optional[Dimension]:
    if not raw:
        return None
    if raw not in DIMENSIONS:
        raise QueryError(
            f"Unknown dimension {raw!r}. The dimensions are: {', '.join(DIMENSIONS)}"
        )
    return DIMENSIONS[raw]


def _range(website_id: int, start: datetime, end: datetime) -> List:
    return [
        Pageview.website_id == website_id,
        Pageview.timestamp >= start,
        Pageview.timestamp <= end,
        counted(website_id),
    ]


def _pageview_metrics(db, value, conditions, grouped: bool) -> Dict[object, Dict]:
    query = select(
        value.label("value"),
        func.count(distinct(Pageview.visitor_hash)).label("visitors"),
        func.count(Pageview.id).label("pageviews"),
    ).where(and_(*conditions))
    # Postgres refuses GROUP BY on a constant: without a dimension there is
    # one row and nothing to group.
    if grouped:
        query = query.group_by(value)
    rows = db.execute(query).all()
    return {r.value: {"visitors": r.visitors, "pageviews": r.pageviews} for r in rows}


def _visit_metrics(db, value, range_conditions, conditions) -> Dict[object, Dict]:
    """Visits, bounce rate, duration and depth per value of the visit's first
    pageview. The same visit as _numbered_visits, with the value carried."""
    ordered = select(
        Pageview.visitor_hash.label("visitor_hash"),
        Pageview.timestamp.label("ts"),
        value.label("value"),
        case((and_(*conditions), 1), else_=0).label("matched"),
        func.lag(Pageview.timestamp).over(
            partition_by=Pageview.visitor_hash, order_by=Pageview.timestamp,
        ).label("previous_ts"),
    ).where(and_(*range_conditions)).subquery()

    started = select(
        ordered,
        case(
            (ordered.c.previous_ts.is_(None), 1),
            (func.extract("epoch", ordered.c.ts - ordered.c.previous_ts) > VISIT_TIMEOUT_SECONDS, 1),
            else_=0,
        ).label("starts_a_visit"),
    ).subquery()

    numbered = select(
        started.c.visitor_hash, started.c.ts, started.c.value, started.c.matched,
        func.sum(started.c.starts_a_visit).over(
            partition_by=started.c.visitor_hash, order_by=started.c.ts, rows=(None, 0),
        ).label("visit_number"),
    ).subquery()

    visits = select(
        func.array_agg(aggregate_order_by(numbered.c.value, numbered.c.ts))[1].label("value"),
        func.count().label("views"),
        func.extract("epoch", func.max(numbered.c.ts) - func.min(numbered.c.ts)).label("seconds"),
    ).group_by(
        numbered.c.visitor_hash, numbered.c.visit_number
    ).having(func.max(numbered.c.matched) == 1).subquery()

    rows = db.execute(
        select(
            visits.c.value,
            func.count().label("visits"),
            func.avg(case((visits.c.views == 1, 1.0), else_=0.0)).label("bounce"),
            func.avg(visits.c.seconds).label("seconds"),
            func.avg(visits.c.views).label("depth"),
        ).group_by(visits.c.value)
    ).all()
    return {
        r.value: {
            "visits": r.visits,
            "bounce_rate": round(float(r.bounce) * 100, 1) if r.bounce is not None else 0.0,
            "visit_duration": int(r.seconds) if r.seconds is not None else 0,
            "views_per_visit": round(float(r.depth), 2) if r.depth is not None else 0.0,
        }
        for r in rows
    }


def _sorted(rows: List[Dict], order: Optional[str], metrics, dimension) -> List[Dict]:
    """By `order`, "name" or "name:asc" / "name:desc", a missing value last.

    Without one: by date or hour in time order, else by the first metric,
    largest first.
    """
    if not order:
        if dimension and dimension.name in ("date", "hour"):
            order = f"{dimension.name}:asc"
        else:
            order = f"{metrics[0]}:desc"
    name, _, direction = order.partition(":")
    if name not in metrics and not (dimension and name == dimension.name):
        raise QueryError(f"Sort by a metric that was asked for, or by the dimension, not {name!r}")
    if direction not in ("", "asc", "desc"):
        raise QueryError("A sort is name, name:asc or name:desc")
    descending = direction == "desc" or (direction == "" and name in metrics)
    present = sorted((r for r in rows if r[name] is not None), key=lambda r: r[name], reverse=descending)
    return present + [r for r in rows if r[name] is None]


def run(
    db: Session,
    website_id: int,
    tz: str,
    start: datetime,
    end: datetime,
    metrics: Sequence[str],
    dimension: Optional[Dimension],
    filters: FilterSet,
    limit: int = 100,
    offset: int = 0,
    order: Optional[str] = None,
) -> Dict:
    """The rows of the answer, sorted and cut to one page, and how many
    rows there are in all."""
    range_conditions = _range(website_id, start, end)
    conditions = range_conditions + filters.conditions()
    value = dimension.column(tz) if dimension else literal(None)

    by_value: Dict[object, Dict] = {}
    if any(m in PAGEVIEW_METRICS for m in metrics):
        for key, numbers in _pageview_metrics(db, value, conditions, dimension is not None).items():
            by_value.setdefault(key, {}).update(numbers)
    if any(m in VISIT_METRICS for m in metrics):
        for key, numbers in _visit_metrics(db, value, range_conditions, conditions).items():
            by_value.setdefault(key, {}).update(numbers)

    zero = {m: 0 for m in METRICS}
    rows = []
    for key, numbers in by_value.items():
        row = {m: numbers.get(m, zero[m]) for m in metrics}
        if dimension:
            row = {dimension.name: dimension.write(key) if key is not None else None, **row}
        rows.append(row)
    if not dimension and not rows:
        rows = [{m: zero[m] for m in metrics}]

    rows = _sorted(rows, order, metrics, dimension)
    return {"total_rows": len(rows), "results": rows[offset:offset + limit]}
