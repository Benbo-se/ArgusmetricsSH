"""How far visitors got through a funnel, counted when it is read (#209).

A funnel used to be recorded as pageviews arrived, into funnel_events. So it
had nothing from before it was made, a step could only be one exact path,
and nothing could be a step that was not a pageview. Now it is counted from
the pageviews and custom events themselves, every time it is shown:

  - a step is a page, where * stands for anything (/order/*/done), or a
    custom event by name
  - a new funnel shows the history the site already has
  - an ordered funnel counts a step only when it was reached after the step
    before it; an unordered one when the visitor reached it at all

A step counts the visitors who reached it and every step before it, so a
later step can never hold more people than an earlier one. A visitor is the
daily hash, so a funnel is walked within a day, which is also as far as the
data can follow anyone.

With `filters`, the funnel is the one walked by visitors who have a matching
pageview in the same period (FilterSet.visitor_conditions). The period
before is counted the same way, for the comparison on the card.
"""
from bisect import bisect_left
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Set

from sqlalchemy import case, func

from app.models.custom_event import CustomEvent
from app.models.funnel import Funnel
from app.models.pageview import Pageview
from app.services.filters import FilterSet, counted, visitor_conditions

#: A page as a step compares it: no query string or fragment, no trailing
#: slash except on the root. The same rule page goals use.
_bare = func.split_part(func.split_part(Pageview.path, "?", 1), "#", 1)
PAGE = case(
    (func.length(_bare) > 1, func.coalesce(func.nullif(func.rtrim(_bare, "/"), ""), "/")),
    else_=_bare,
)


def like_pattern(pattern: str) -> str:
    """A step's page pattern as a LIKE pattern: \\, % and _ escaped first,
    so a step on /50%_off does not match /50xyoff, then * as %."""
    escaped = pattern.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped.replace("*", "%")


def step_page(path: str) -> str:
    """A step's page compared the way a pageview is: a funnel made before
    steps were checked may hold /pricing?x=1 or /pricing/."""
    page = path.partition("?")[0].partition("#")[0]
    if len(page) > 1:
        page = page.rstrip("/") or "/"
    return page


def step_event(step: dict) -> Optional[str]:
    return step.get("event") or step.get("event_name") or None


def _times(db, funnel: Funnel, step: dict, start: datetime, end: datetime,
           filters: Optional[FilterSet]) -> Dict[str, List[datetime]]:
    """When each visitor reached this step in the period, earliest first."""
    event = step_event(step)
    if event:
        model, column = CustomEvent, CustomEvent.visitor_hash
        matches = [CustomEvent.event_name == event]
    elif step.get("path"):
        model, column = Pageview, Pageview.visitor_hash
        matches = [PAGE.like(like_pattern(step_page(step["path"])), escape="\\"),
                   counted(funnel.website_id)]
    else:
        return {}
    rows = db.query(column, model.timestamp).filter(
        model.website_id == funnel.website_id,
        model.timestamp >= start,
        model.timestamp < end,
        *matches,
        *visitor_conditions(filters, column, funnel.website_id, start, end),
    ).order_by(column, model.timestamp)
    reached: Dict[str, List[datetime]] = {}
    for visitor, at in rows:
        reached.setdefault(visitor, []).append(at)
    return reached


def _walk(steps: List[dict], per_step: List[Dict[str, List[datetime]]], ordered: bool):
    """Visitors still in after each step, and the ones who finished."""
    if not steps:
        return [], set()
    counts = []
    if not ordered:
        remaining: Set[str] = set(per_step[0])
        counts.append(len(remaining))
        for reached in per_step[1:]:
            remaining &= set(reached)
            counts.append(len(remaining))
        return counts, remaining

    # In order: the earliest time each visitor could be at the current step,
    # having gone through every one before it in that order.
    at = {visitor: times[0] for visitor, times in per_step[0].items()}
    counts.append(len(at))
    for reached in per_step[1:]:
        following = {}
        for visitor, since in at.items():
            times = reached.get(visitor)
            if not times:
                continue
            i = bisect_left(times, since)
            if i < len(times):
                following[visitor] = times[i]
        at = following
        counts.append(len(at))
    return counts, set(at)


def _count(db, funnel, steps, start, end, filters):
    per_step = [_times(db, funnel, step, start, end, filters) for step in steps]
    return _walk(steps, per_step, bool(getattr(funnel, "ordered", False)))


def finishers_revenue(db, website_id: int, visitors: Set[str], start, end) -> Optional[dict]:
    """What the visitors who finished spent in the period: net of refunds,
    in the currency the website sells the most orders in, each order counted
    by its transaction. The goals page's rule (goal_revenue), for one set of
    visitors. None when they ordered nothing."""
    from sqlalchemy import distinct, select

    from app.models.ecommerce_event import EcommerceEvent

    if not visitors:
        return None
    currency = db.execute(
        select(EcommerceEvent.currency)
        .where(EcommerceEvent.website_id == website_id, EcommerceEvent.event_type == "purchase")
        .group_by(EcommerceEvent.currency)
        .order_by(func.count(EcommerceEvent.id).desc(), EcommerceEvent.currency)
        .limit(1)
    ).scalar()
    if not currency:
        return None
    is_purchase = EcommerceEvent.event_type == "purchase"
    orders, revenue = db.execute(
        select(
            func.count(distinct(case((is_purchase, EcommerceEvent.transaction_id)))),
            func.sum(case((is_purchase, EcommerceEvent.revenue), else_=-EcommerceEvent.revenue)),
        ).where(
            EcommerceEvent.website_id == website_id,
            EcommerceEvent.timestamp >= start,
            EcommerceEvent.timestamp < end,
            EcommerceEvent.event_type.in_(("purchase", "refund")),
            EcommerceEvent.currency == currency,
            EcommerceEvent.revenue.isnot(None),
            EcommerceEvent.visitor_hash.in_(list(visitors)),
        )
    ).one()
    if not orders:
        return None
    return {"orders": orders, "revenue": round(float(revenue or 0), 2), "currency": currency}


def funnel_stats(
    db, funnel: Funnel, days: int = 30, now: datetime = None,
    filters: Optional[FilterSet] = None,
) -> dict:
    now = now or datetime.now(timezone.utc)
    start = now - timedelta(days=days)
    steps = sorted(funnel.steps or [], key=lambda s: s.get("step") or 0)

    counts, finished = _count(db, funnel, steps, start, now, filters)
    before, _ = _count(db, funnel, steps, start - timedelta(days=days), start, filters)

    entered = counts[0] if counts else 0
    entered_before = before[0] if before else 0
    completed_before = before[-1] if before else 0
    return {
        "funnel_id": funnel.id,
        "funnel_name": funnel.name,
        "ordered": bool(getattr(funnel, "ordered", False)),
        "total_visitors": entered,
        "steps": [
            {
                "step": step.get("step"),
                "name": step.get("name"),
                "visitors": n,
                "conversion_rate": round(n / entered * 100, 2) if entered else 0,
                "previous_visitors": b,
            }
            for step, n, b in zip(steps, counts, before)
        ],
        # What the ones who finished went on to spend (#209).
        "revenue": finishers_revenue(db, funnel.website_id, finished, start, now),
        "previous": {
            "total_visitors": entered_before,
            "completed": completed_before,
            "conversion_rate": (
                round(completed_before / entered_before * 100, 2) if entered_before else 0
            ),
        },
    }
