"""
What each campaign brought: visitors, conversions and revenue side by side.

A campaign is the three tags a link can carry, utm_source, utm_medium and
utm_campaign, and a row here is one combination of them. A visitor belongs to
a row when one of their counted pageviews in the period carries it.

A goal conversion or a purchase has no campaign of its own. It has the
visitor's hash, the one their pageviews carry, so a conversion belongs to a
campaign when the visitor who made it arrived with it. That is the same rule
a filter uses everywhere else (FilterSet.visitor_conditions), which is why
the figures on a row agree with the dashboard filtered on that row.

Two things follow from the hash changing every day, and the page says both:

- A click on Monday and an order on Wednesday are two visitors. The order is
  not in the Monday campaign's row. Nothing is kept in the browser that
  could tie them, and that is the point of the product.
- A visitor who arrives through two campaigns on one day is in both rows, and
  so is what they did. Rows therefore do not add up to the total, which is
  counted separately and counts everybody once.
"""
from datetime import datetime
from typing import Dict, List, Optional

from sqlalchemy import and_, case, distinct, func, select
from sqlalchemy.orm import Session

from app.models.ecommerce_event import EcommerceEvent
from app.models.goal import GoalConversion
from app.models.pageview import Pageview
from app.services.filters import FilterSet, counted, engaged_row

#: The rows shown. A site has a handful of campaigns or a few dozen; past
#: this the list is somebody's per-recipient tags, and the page says how many
#: were left out.
MAX_ROWS = 100


def _rate(part: int, whole: int) -> Optional[float]:
    """A share in percent to one decimal, held at 100, None over nothing."""
    if not whole:
        return None
    return min(round(part / whole * 100, 1), 100.0)


def _row(visitors, views, engaged, conversions, converters, orders, revenue) -> Dict:
    visitors = visitors or 0
    revenue = float(revenue or 0)
    return {
        "visitors": visitors,
        "views": views or 0,
        "engaged": engaged or 0,
        "engaged_rate": _rate(engaged or 0, visitors),
        "conversions": conversions or 0,
        "converters": converters or 0,
        "rate": _rate(converters or 0, visitors),
        "orders": orders or 0,
        "revenue": revenue,
        "revenue_per_visitor": round(revenue / visitors, 2) if visitors else None,
    }


def campaign_report(
    db: Session,
    website_id: int,
    start_date: datetime,
    end_date: datetime,
    currency: str,
    filters: Optional[FilterSet] = None,
    goal_id: Optional[int] = None,
) -> Dict:
    """Per campaign and in total: visitors, engaged, conversions, orders, revenue.

    `goal_id` narrows the conversions to one goal; without it they are all
    goals'. `currency` is the one revenue is reported in, as everywhere
    revenue is shown (EcommerceService.resolve_currency). `filters` narrows
    the pageviews a visitor can belong through.

    Returns {"rows": [...], "total": {...}, "site_visitors": int,
    "left_out": int}. Rows are sorted by visitors, and each carries
    utm_source, utm_medium and utm_campaign beside its figures. "total" is
    every tagged visitor counted once. "site_visitors" is everybody in the
    period, tagged or not, under the same filters.
    """
    in_range = [
        Pageview.website_id == website_id,
        Pageview.timestamp >= start_date,
        Pageview.timestamp <= end_date,
        counted(website_id),
        *(filters.conditions() if filters else []),
    ]
    is_tagged = func.coalesce(
        Pageview.utm_source, Pageview.utm_medium, Pageview.utm_campaign
    ).isnot(None)

    # One row per visitor and campaign. Everything below joins to this, so a
    # visitor with forty pageviews does not make forty copies of their order.
    arrived = (
        select(
            Pageview.visitor_hash.label("visitor_hash"),
            Pageview.utm_source.label("source"),
            Pageview.utm_medium.label("medium"),
            Pageview.utm_campaign.label("campaign"),
            func.count(Pageview.id).label("views"),
            func.bool_or(engaged_row()).label("engaged"),
        )
        .where(and_(*in_range, is_tagged))
        .group_by(
            Pageview.visitor_hash, Pageview.utm_source,
            Pageview.utm_medium, Pageview.utm_campaign,
        )
        .subquery()
    )
    tags = (arrived.c.source, arrived.c.medium, arrived.c.campaign)

    conversions_in_range = [
        GoalConversion.website_id == website_id,
        GoalConversion.timestamp >= start_date,
        GoalConversion.timestamp <= end_date,
        *([GoalConversion.goal_id == goal_id] if goal_id is not None else []),
    ]
    conversion_join = and_(
        GoalConversion.visitor_hash == arrived.c.visitor_hash, *conversions_in_range
    )
    is_purchase = EcommerceEvent.event_type == "purchase"
    orders_in_range = [
        EcommerceEvent.website_id == website_id,
        EcommerceEvent.timestamp >= start_date,
        EcommerceEvent.timestamp <= end_date,
        EcommerceEvent.event_type.in_(("purchase", "refund")),
        EcommerceEvent.currency == currency.upper(),
        EcommerceEvent.revenue.isnot(None),
    ]
    order_join = and_(EcommerceEvent.visitor_hash == arrived.c.visitor_hash, *orders_in_range)
    # Net of refunds, and an order counted by its transaction, as on the
    # revenue page.
    revenue = func.sum(case((is_purchase, EcommerceEvent.revenue), else_=-EcommerceEvent.revenue))
    orders = func.count(distinct(case((is_purchase, EcommerceEvent.transaction_id))))

    def figures(grouped: bool) -> Dict:
        """The three halves of the report, per campaign or over all of them.

        Three queries and not one: joining conversions and orders to the same
        row at once would multiply each by the other.
        """
        by = tags if grouped else ()
        # Over all campaigns a visitor in two of them is one visitor.
        visitor = arrived.c.visitor_hash
        traffic = db.execute(
            select(
                *by,
                func.count(distinct(visitor)),
                func.sum(arrived.c.views),
                func.count(distinct(visitor)).filter(arrived.c.engaged),
            ).group_by(*by)
        ).all()
        if grouped:
            converted = db.execute(
                select(*by, func.count(GoalConversion.id), func.count(distinct(GoalConversion.visitor_hash)))
                .select_from(arrived.join(GoalConversion, conversion_join))
                .group_by(*by)
            ).all()
            ordered = db.execute(
                select(*by, orders, revenue)
                .select_from(arrived.join(EcommerceEvent, order_join))
                .group_by(*by)
            ).all()
        else:
            # Without the grouping the join would count a conversion once per
            # campaign its visitor arrived with, so ask by membership instead.
            tagged_visitors = select(arrived.c.visitor_hash)
            converted = db.execute(
                select(func.count(GoalConversion.id), func.count(distinct(GoalConversion.visitor_hash)))
                .where(and_(*conversions_in_range, GoalConversion.visitor_hash.in_(tagged_visitors)))
            ).all()
            ordered = db.execute(
                select(orders, revenue)
                .where(and_(*orders_in_range, EcommerceEvent.visitor_hash.in_(tagged_visitors)))
            ).all()

        width = len(by)
        merged: Dict[tuple, Dict] = {}
        for row in traffic:
            merged[tuple(row[:width])] = {"traffic": row[width:]}
        for row in converted:
            merged.setdefault(tuple(row[:width]), {})["converted"] = row[width:]
        for row in ordered:
            merged.setdefault(tuple(row[:width]), {})["ordered"] = row[width:]
        return merged

    rows: List[Dict] = []
    for key, parts in figures(grouped=True).items():
        if "traffic" not in parts:
            continue
        source, medium, campaign = key
        rows.append({
            "utm_source": source,
            "utm_medium": medium,
            "utm_campaign": campaign,
            **_row(*parts["traffic"], *parts.get("converted", (0, 0)), *parts.get("ordered", (0, 0))),
        })
    rows.sort(key=lambda r: (-r["visitors"], -r["revenue"], r["utm_campaign"] or "", r["utm_source"] or ""))

    overall = figures(grouped=False).get((), {})
    total = _row(
        *overall.get("traffic", (0, 0, 0)),
        *overall.get("converted", (0, 0)),
        *overall.get("ordered", (0, 0)),
    )

    site_visitors = db.execute(
        select(func.count(distinct(Pageview.visitor_hash))).where(and_(*in_range))
    ).scalar() or 0

    return {
        "rows": rows[:MAX_ROWS],
        "left_out": max(len(rows) - MAX_ROWS, 0),
        "total": total,
        "site_visitors": site_visitors,
    }
