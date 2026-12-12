"""Every row of a report, not the first ten (#207).

The lists on the analytics page stop at ten rows, which is right for a
glance and hides the long tail: every page under a directory, the forty
referrers after the big ones, the campaign contents nobody listed anywhere.
This reads one dimension in full, with a search, a sort and pages.

One query for the page of rows and one for the totals. The rows carry
visitors as well as views, which the short lists do not: a page reloaded
forty times by one person and a page read once by forty are different pages.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional

from sqlalchemy import and_, func
from sqlalchemy.orm import Session

from app.models.pageview import Pageview
from app.models.website import Website
from app.services.filters import PAGE_PATH, UNKNOWN, FilterSet, counted, engaged_row
from app.services.traffic_sources import own_referrer_regex

PER_PAGE = 50
#: A file somebody opens in a spreadsheet, not a dump of the table.
EXPORT_ROWS = 10_000


@dataclass(frozen=True)
class Report:
    """One dimension that can be listed in full."""
    name: str
    #: The page's heading, in the plural: "Pages", "Referrers".
    title: str
    #: The column's heading, in the singular.
    label: str
    column: object
    #: Whether rows without a value are listed, as "Unknown". Where they are
    #: not, a missing value means the thing did not happen (no referrer, no
    #: tag) and there is nothing to list.
    unknown: bool = False


REPORTS: Dict[str, Report] = {
    r.name: r for r in (
        Report("page", "Pages", "Page", PAGE_PATH),
        Report("referrer", "Referrers", "Referrer", Pageview.referrer),
        Report("country", "Countries", "Country", Pageview.country),
        Report("utm_source", "Campaign sources", "UTM source", Pageview.utm_source),
        Report("utm_medium", "Campaign mediums", "UTM medium", Pageview.utm_medium),
        Report("utm_campaign", "Campaign names", "UTM campaign", Pageview.utm_campaign),
        Report("utm_content", "Campaign contents", "UTM content", Pageview.utm_content),
        Report("utm_term", "Campaign terms", "UTM term", Pageview.utm_term),
        Report("browser", "Browsers", "Browser", Pageview.browser, unknown=True),
        Report("os", "Operating systems", "Operating system", Pageview.os, unknown=True),
        Report("device", "Devices", "Device", Pageview.device_type, unknown=True),
        Report("language", "Languages", "Language", Pageview.language, unknown=True),
        Report("hostname", "Hostnames", "Hostname", Pageview.hostname, unknown=True),
    )
}

SORTS = ("visitors", "views")


def report_detail(
    db: Session,
    website_id: int,
    report: Report,
    start_date: datetime,
    end_date: datetime,
    filters: Optional[FilterSet] = None,
    search: str = "",
    sort: str = "visitors",
    page: int = 1,
    per_page: int = PER_PAGE,
) -> Dict:
    """One page of a report's rows, and what they are a share of.

    Returns {"rows": [{"value", "visitors", "views", "engaged", "share"}],
    "row_count", "page", "pages", "total_views", "total_visitors"}. The share
    is of the views in the period and the filters, before the search: a
    search narrows which rows are listed, not what they are measured against.
    """
    conditions = [
        Pageview.website_id == website_id,
        Pageview.timestamp >= start_date,
        Pageview.timestamp < end_date,
        counted(website_id),
    ]
    if filters:
        conditions.extend(filters.conditions())

    total_views, total_visitors = db.query(
        func.count(Pageview.id), func.count(func.distinct(Pageview.visitor_hash))
    ).filter(and_(*conditions)).one()

    if report.unknown:
        value = func.coalesce(func.nullif(report.column, ""), UNKNOWN)
    else:
        value = report.column
        conditions.extend([report.column.isnot(None), report.column != ""])

    if report.name == "referrer":
        # The site's own pages are navigation, not a source, as in the short
        # list on the analytics page.
        own = own_referrer_regex(
            db.query(Website.domain).filter(Website.id == website_id).scalar()
        )
        if own:
            conditions.append(Pageview.referrer.op("!~*")(own))

    search = (search or "").strip()
    if search:
        conditions.append(value.icontains(search, autoescape=True))

    visitors = func.count(func.distinct(Pageview.visitor_hash))
    views = func.count(Pageview.id)
    engaged = func.count(func.distinct(Pageview.visitor_hash)).filter(engaged_row())
    grouped = (
        db.query(
            value.label("value"),
            visitors.label("visitors"),
            views.label("views"),
            engaged.label("engaged"),
            func.count().over().label("row_count"),
        )
        .filter(and_(*conditions))
        .group_by(value)
    )
    first, second = (views, visitors) if sort == "views" else (visitors, views)
    page = max(1, page)
    found = (
        grouped.order_by(first.desc(), second.desc(), value.asc())
        .limit(per_page)
        .offset((page - 1) * per_page)
        .all()
    )

    row_count = found[0].row_count if found else 0
    if not found and page > 1:
        # Past the end: say how many rows there are, so the page can offer the
        # way back instead of an empty table with no explanation.
        row_count = db.query(func.count(func.distinct(value))).filter(and_(*conditions)).scalar() or 0

    rows: List[Dict] = [
        {
            "value": r.value,
            "visitors": r.visitors,
            "views": r.views,
            "engaged": r.engaged,
            "share": round(r.views / total_views * 100, 1) if total_views else 0.0,
        }
        for r in found
    ]
    return {
        "rows": rows,
        "row_count": row_count,
        "page": page,
        "pages": max(1, -(-row_count // per_page)),
        "total_views": total_views,
        "total_visitors": total_visitors,
    }
