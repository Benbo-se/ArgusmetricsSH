"""
Analytics query service for dashboard statistics and reporting.

Handles dashboard stats, timeseries data, comparison calculations,
and realtime analytics.
"""
import logging
from bisect import bisect_right
from typing import Optional, Dict, List, Tuple
from zoneinfo import ZoneInfo
from datetime import datetime, timedelta, timezone
from sqlalchemy.orm import Session
from sqlalchemy import func, and_, case, distinct, select

from app.models.pageview import Pageview
from app.models.website import Website
from app.services.traffic_sources import classify_channel, own_referrer_regex, source_sql
from app.services.filters import PAGE_PATH, FilterSet, counted, engaged_row, left_out
from app.services.visitor_dimensions import dimension_reports
from app.utils.date_helpers import (
    DEFAULT_TIMEZONE, as_utc, hour_start, local_date, sql_local_day, sql_local_hour,
)

logger = logging.getLogger(__name__)

# How long a visitor may be idle before their next pageview counts as a new
# visit. Thirty minutes is the industry convention, so the numbers below are
# comparable to what anyone reading them has seen elsewhere, and it matches the
# window the scroll-depth completion already uses.
VISIT_TIMEOUT_SECONDS = 1800


class AnalyticsQueryService:
    """Service for querying analytics data."""

    def __init__(self, db: Session, goals_service=None, events_service=None, recording_service=None):
        self.db = db
        self._goals = goals_service
        self._events = events_service
        self._recording = recording_service

    def _abort(self, what: str) -> None:
        """Log a failed query and clear the transaction it aborted.

        Postgres refuses every later statement in a transaction after one
        fails, so without the rollback the next query in the same request
        fails with "current transaction is aborted" and hides the real error.
        Callers re-raise: an empty result and a failed query used to look the
        same on the screen, and a timeout showed up as a quiet day.
        """
        logger.error(f"Error {what}", exc_info=True)
        self.db.rollback()

    def _base_conditions(
        self,
        website_id: int,
        start_date: datetime,
        end_date: datetime,
        filters: Optional[FilterSet] = None
    ) -> List:
        """Which pageviews a set of numbers is allowed to see.

        One place, because the previous period used to build its own shorter
        version without the filters. So with a filter on, the arrow compared a
        filtered week against an unfiltered one and pointed the wrong way,
        confidently.
        """
        conditions = self._range_conditions(website_id, start_date, end_date)
        if filters:
            conditions.extend(filters.conditions())
        return conditions

    def _get_visit_stats(
        self, conditions: List, range_conditions: Optional[List] = None
    ) -> Dict:
        """Group pageviews into visits, and measure them.

        A visitor hash is not a visit. Someone who reads three pages this
        morning and two tonight is one visitor and two visits, and the
        difference is the whole of bounce rate and visit duration: the numbers
        every other analytics tool leads with and this dashboard did not have,
        because it only ever counted pageviews and distinct visitors.

        Visits are derived at query time rather than stored. Nothing about a
        session is written down, no identifier follows anyone between visits,
        and the daily-rotating visitor hash still makes the whole thing forget
        itself every midnight. A stored session id would have been cheaper to
        query and would have been the one piece of state we have spent this
        whole project not keeping.

        The work is three window functions: look back at each visitor's
        previous pageview, mark the ones that follow a long enough gap as
        starting a visit, and running-sum those marks to number the visits.

        Duration is the span from a visit's first pageview to its last, so a
        single-pageview visit is zero seconds. That is what makes it a bounce,
        and it is averaged in rather than excluded, which is what Plausible and
        GA both do; excluding them would make the number look better without
        meaning more.

        `conditions` is what the screen is filtered on; `range_conditions` is
        only the site and the time range. Visits are built from every pageview
        in the range and the filter then picks which visits count, so a filter
        on /pricing measures the whole visit of everyone who saw /pricing
        rather than turning each of them into a one-page bounce. Without
        `range_conditions` the two are the same, which is the unfiltered case.
        """
        try:
            numbered = self._numbered_visits(range_conditions or conditions, conditions)

            visits = select(
                func.count().label("views"),
                func.extract(
                    "epoch", func.max(numbered.c.ts) - func.min(numbered.c.ts)
                ).label("seconds"),
            ).group_by(
                numbered.c.visitor_hash, numbered.c.visit_number
            ).having(
                func.max(numbered.c.matched) == 1
            ).subquery()

            row = self.db.execute(
                select(
                    func.count().label("total_visits"),
                    func.avg(visits.c.views).label("views_per_visit"),
                    func.avg(
                        case((visits.c.views == 1, 1.0), else_=0.0)
                    ).label("bounce_share"),
                    func.avg(visits.c.seconds).label("seconds"),
                ).select_from(visits)
            ).one()

            return {
                "total_visits": int(row.total_visits or 0),
                "views_per_visit": (
                    round(float(row.views_per_visit), 2)
                    if row.views_per_visit is not None else 0.0
                ),
                "bounce_rate": (
                    round(float(row.bounce_share) * 100, 1)
                    if row.bounce_share is not None else 0.0
                ),
                "avg_visit_seconds": (
                    int(row.seconds) if row.seconds is not None else 0
                ),
            }

        except Exception:  # noqa: BLE001
            self._abort("calculating visit stats")
            raise

    @staticmethod
    def _range_conditions(
        website_id: int, start_date: datetime, end_date: datetime
    ) -> List:
        """The site and the time range, and nothing a user can filter on.

        And the pageviews that are counted at all: traffic labelled as coming
        from a hosting provider is left out here, so that it is left out of
        the visits built from this as well as of every total (#103).
        """
        return [
            Pageview.website_id == website_id,
            Pageview.timestamp >= start_date,
            Pageview.timestamp <= end_date,
            counted(website_id),
        ]

    def count_kept_out(
        self, website_id: int, start_date: datetime, end_date: datetime
    ) -> int:
        """How many pageviews in the range were left out as hosting traffic.

        For the one line on the dashboard that says so. Nought on a website
        that has turned the exclusion off, where nothing is left out, and
        nought when the count cannot be made: the line is a courtesy and must
        not take the page down with it.
        """
        try:
            return self.db.query(func.count(Pageview.id)).filter(
                Pageview.website_id == website_id,
                Pageview.timestamp >= start_date,
                Pageview.timestamp <= end_date,
                left_out(website_id),
            ).scalar() or 0
        except Exception:  # noqa: BLE001
            self._abort("counting hosting-provider pageviews")
            return 0

    @staticmethod
    def _numbered_visits(range_conditions: List, matching_conditions: List):
        """Every pageview in the range, numbered into visits.

        The single definition of a visit: a visitor's pageviews, split wherever
        the gap to the previous one exceeds VISIT_TIMEOUT_SECONDS. Visit stats
        and entry/exit pages both read it, so they cannot drift apart again.
        `matched` is 1 on the rows the filter lets through; a visit is kept if
        any of its rows matched.
        """
        ordered = select(
            Pageview.id.label("id"),
            Pageview.visitor_hash.label("visitor_hash"),
            Pageview.timestamp.label("ts"),
            Pageview.path.label("path"),
            case((and_(*matching_conditions), 1), else_=0).label("matched"),
            func.lag(Pageview.timestamp).over(
                partition_by=Pageview.visitor_hash,
                order_by=Pageview.timestamp,
            ).label("previous_ts"),
        ).where(and_(*range_conditions)).subquery()

        started = select(
            ordered.c.id,
            ordered.c.visitor_hash,
            ordered.c.ts,
            ordered.c.path,
            ordered.c.matched,
            case(
                # The visitor's first pageview in the range always starts
                # one. A visit running across the boundary is counted from
                # where the range begins, which is the same convention the
                # pageview count already uses.
                (ordered.c.previous_ts.is_(None), 1),
                (
                    func.extract("epoch", ordered.c.ts - ordered.c.previous_ts)
                    > VISIT_TIMEOUT_SECONDS,
                    1,
                ),
                else_=0,
            ).label("starts_a_visit"),
        ).subquery()

        return select(
            started.c.id,
            started.c.visitor_hash,
            started.c.ts,
            started.c.path,
            started.c.matched,
            func.sum(started.c.starts_a_visit).over(
                partition_by=started.c.visitor_hash,
                order_by=started.c.ts,
                rows=(None, 0),
            ).label("visit_number"),
        ).subquery()

    def _entry_exit_pages(self, range_conditions: List, matching_conditions: List):
        """Where visits began and where they ended, as (entries, exits) rows.

        By visit, as the dashboard says: the first and last pageview of each
        visit, using the same thirty minute definition as the visit numbers.
        With a filter on, it is the visits that touched a matching page, and
        the entry is where such a visit really began, not the matching page.
        """
        numbered = self._numbered_visits(range_conditions, matching_conditions)
        visit = (numbered.c.visitor_hash, numbered.c.visit_number)
        ranked = select(
            numbered.c.path,
            func.row_number().over(
                partition_by=visit, order_by=(numbered.c.ts, numbered.c.id)
            ).label("from_start"),
            func.row_number().over(
                partition_by=visit,
                order_by=(numbered.c.ts.desc(), numbered.c.id.desc()),
            ).label("from_end"),
            func.max(numbered.c.matched).over(partition_by=visit).label("visit_matched"),
        ).subquery()

        page = func.split_part(ranked.c.path, "?", 1)

        def top(rank_column, label):
            return self.db.execute(
                select(page.label("path"), func.count().label(label))
                .where(rank_column == 1, ranked.c.visit_matched == 1)
                .group_by(page)
                .order_by(func.count().desc())
                .limit(10)
            ).all()

        return top(ranked.c.from_start, "entries"), top(ranked.c.from_end, "exits")

    def get_dashboard_stats(
        self,
        website_id: int,
        start_date: datetime,
        end_date: datetime,
        compare: bool = False,
        filters: Optional[FilterSet] = None,
        tz: str = DEFAULT_TIMEZONE,
        bucket: str = "day",
        previous: Optional[Tuple[datetime, datetime]] = None
    ) -> Dict:
        """Get dashboard statistics for a date range.

        `tz` is the website's time zone: the days of the time series are days
        in that zone. The range itself is two instants and is not affected.

        `bucket` is 'day' or 'hour', the width of a point in the time series.

        `previous` is the range to compare against when `compare` is set, as
        two instants. Without it the comparison is the period just before, of
        the same length in seconds, which is what a rolling range wants; a
        calendar range or a comparison with last year passes its own.
        """
        logger.info(
            f"Getting dashboard stats: website_id={website_id}, "
            f"start={start_date}, end={end_date}, compare={compare}, "
            f"filters={filters}"
        )

        try:
            base_conditions = self._base_conditions(
                website_id, start_date, end_date, filters
            )

            # Total pageviews
            total_pageviews = self.db.query(func.count(Pageview.id)).filter(
                and_(*base_conditions)
            ).scalar()

            # Unique visitors
            unique_visitors = self.db.query(
                func.count(distinct(Pageview.visitor_hash))
            ).filter(
                and_(*base_conditions)
            ).scalar()

            # How many of them did anything (#298). A visitor counts when
            # the tracker reported a key, a pointer or a touch on one of
            # their pageviews, or a scroll depth, which is all that rows
            # older than that report have to go on. The second value says
            # whether any such report exists in the period, so the page can
            # call the number what it is.
            engaged_visitors, engagement_reported = self.db.query(
                func.count(distinct(Pageview.visitor_hash)).filter(engaged_row()),
                func.bool_or(Pageview.engaged),
            ).filter(
                and_(*base_conditions)
            ).one()

            # Top pages
            # avg_scroll comes along for free: it is the same grouping, and
            # the column has been written on every pageview since the tracker
            # was built while nothing ever read it. Averaged over the rows
            # that have a value, since a visitor who leaves before the script
            # measures anything records NULL rather than nought.
            top_pages = self.db.query(
                PAGE_PATH.label('path'),
                func.count(Pageview.id).label('views'),
                func.avg(Pageview.scroll_depth).label('avg_scroll')
            ).filter(
                and_(*base_conditions)
            ).group_by(PAGE_PATH)\
             .order_by(func.count(Pageview.id).desc())\
             .limit(10)\
             .all()

            # Entry and exit pages, by visit
            range_conditions = self._range_conditions(website_id, start_date, end_date)
            entry_pages, exit_pages = self._entry_exit_pages(
                range_conditions, base_conditions
            )

            # Top countries
            top_countries = self.db.query(
                Pageview.country,
                func.count(Pageview.id).label('views')
            ).filter(
                and_(*base_conditions, Pageview.country.isnot(None))
            ).group_by(Pageview.country)\
             .order_by(func.count(Pageview.id).desc())\
             .limit(10)\
             .all()

            # Device breakdown
            device_stats = self.db.query(
                Pageview.device_type,
                func.count(Pageview.id).label('views')
            ).filter(
                and_(*base_conditions)
            ).group_by(Pageview.device_type).all()

            # Top referrers. Visits from the site's own domain are navigation,
            # not a source, so they are left out here and counted as Direct below.
            own_domain = self.db.query(Website.domain).filter(
                Website.id == website_id).scalar()
            own_regex = own_referrer_regex(own_domain)
            referrer_conditions = [Pageview.referrer.isnot(None), Pageview.referrer != '']
            if own_regex:
                referrer_conditions.append(Pageview.referrer.op('!~*')(own_regex))
            top_referrers = self.db.query(
                Pageview.referrer,
                func.count(Pageview.id).label('views')
            ).filter(
                and_(*base_conditions, *referrer_conditions)
            ).group_by(Pageview.referrer)\
             .order_by(func.count(Pageview.id).desc())\
             .limit(10)\
             .all()

            # The same, a row per source (#169): google.se and google.com
            # are one, and so are two pages of one site. With a source
            # filtered, top_referrers above is that source's own addresses,
            # which is the list the card shows a level down.
            source = source_sql(Pageview.referrer)
            top_sources = self.db.query(
                source.label('source'),
                func.count(Pageview.id).label('views')
            ).filter(
                and_(*base_conditions, *referrer_conditions, source.isnot(None))
            ).group_by(source)\
             .order_by(func.count(Pageview.id).desc())\
             .limit(10)\
             .all()

            # Top browsers
            top_browsers = self.db.query(
                Pageview.browser,
                func.count(Pageview.id).label('views')
            ).filter(
                and_(*base_conditions)
            ).group_by(Pageview.browser)\
             .order_by(func.count(Pageview.id).desc())\
             .limit(10)\
             .all()

            # Operating system, versions, language, hostname, screen size
            dimensions = dimension_reports(self.db, base_conditions)

            # UTM Campaigns
            utm_campaigns = self.db.query(
                Pageview.utm_source,
                Pageview.utm_medium,
                Pageview.utm_campaign,
                func.count(Pageview.id).label('views')
            ).filter(
                and_(*base_conditions,
                     func.coalesce(Pageview.utm_source, Pageview.utm_medium, Pageview.utm_campaign).isnot(None))
            ).group_by(Pageview.utm_source, Pageview.utm_medium, Pageview.utm_campaign)\
             .order_by(func.count(Pageview.id).desc())\
             .limit(10)\
             .all()

            # Traffic Channels: group in SQL, classify each distinct
            # (referrer origin, medium, source) once, so cost follows the number of
            # distinct sources and not the number of pageviews.
            # The referrer is cut to scheme://host[:port] first: the path says
            # nothing about the channel and would make every article its own group.
            referrer_origin = func.coalesce(
                func.substring(Pageview.referrer, r'^([A-Za-z][A-Za-z0-9+.-]*:(//)?[^/?#]*)'),
                Pageview.referrer)
            channel_groups = self.db.query(
                referrer_origin.label('referrer'),
                Pageview.utm_medium,
                Pageview.utm_source,
                func.count(Pageview.id).label('views')
            ).filter(
                and_(*base_conditions)
            ).group_by(referrer_origin, Pageview.utm_medium, Pageview.utm_source).all()

            channel_counts = {}
            for g in channel_groups:
                channel = classify_channel(g.referrer, g.utm_medium, g.utm_source, own_domain)
                channel_counts[channel] = channel_counts.get(channel, 0) + g.views

            traffic_channels = [
                {"channel": channel, "views": count}
                for channel, count in sorted(
                    channel_counts.items(),
                    key=lambda x: x[1],
                    reverse=True
                )
            ]

            # Goal statistics (delegate to goals service)
            goals_stats = {"goals": [], "total_visitors": 0}
            if self._goals:
                goals_stats = self._goals.get_goal_stats(
                    website_id, start_date, end_date, filters=filters
                )

            # Outbound links and file downloads (delegate to events service)
            outbound_links = []
            file_downloads = []
            if self._events:
                outbound_links = self._events.get_outbound_links(
                    website_id, start_date, end_date, filters=filters
                )
                file_downloads = self._events.get_file_downloads(
                    website_id, start_date, end_date, filters=filters
                )

            # Time series data
            timeseries = self._get_timeseries_data(
                website_id, start_date, end_date, filters, tz=tz, bucket=bucket
            )

            visit_stats = self._get_visit_stats(base_conditions, range_conditions)

            # Site-wide engagement, from a column the tracker has always
            # written. Averaged over the pageviews that reported a depth: a
            # visitor who leaves before the script measures anything records
            # NULL, and counting that as nought would drag the number down
            # with readers who never existed.
            avg_scroll_depth = self.db.query(
                func.avg(Pageview.scroll_depth)
            ).filter(and_(*base_conditions)).scalar()

            stats = {
                "total_pageviews": total_pageviews or 0,
                "unique_visitors": unique_visitors or 0,
                "engaged_visitors": engaged_visitors or 0,
                "engagement_reported": bool(engagement_reported),
                **visit_stats,
                "avg_scroll_depth": (
                    round(float(avg_scroll_depth))
                    if avg_scroll_depth is not None else None
                ),
                "top_pages": [
                    {
                        "path": p.path,
                        "views": p.views,
                        # None when no visitor on that page reported a depth,
                        # which the template shows as a dash rather than 0%.
                        "avg_scroll": round(float(p.avg_scroll)) if p.avg_scroll is not None else None,
                    }
                    for p in top_pages
                ],
                "entry_pages": [
                    {"path": e.path, "entries": e.entries} for e in entry_pages
                ],
                "exit_pages": [
                    {"path": e.path, "exits": e.exits} for e in exit_pages
                ],
                "top_countries": [
                    {"country": c.country, "views": c.views} for c in top_countries
                ],
                # device_type is nullable, and a None key here is not merely
                # ugly: json.dumps sorts keys, so mixing None with strings
                # raises and takes the whole dashboard down with a 500.
                "devices": {
                    (d.device_type or "Unknown"): d.views for d in device_stats
                },
                "top_referrers": [
                    {"referrer": r.referrer, "views": r.views} for r in top_referrers
                ],
                "top_sources": [
                    {"source": r.source, "views": r.views} for r in top_sources
                ],
                "utm_campaigns": [
                    {
                        "utm_source": u.utm_source,
                        "utm_medium": u.utm_medium,
                        "utm_campaign": u.utm_campaign,
                        "views": u.views
                    } for u in utm_campaigns
                ],
                "top_browsers": [
                    {"browser": b.browser, "views": b.views} for b in top_browsers
                ],
                "dimensions": dimensions,
                "traffic_channels": traffic_channels,
                "timeseries": timeseries,
                "timeseries_bucket": bucket,
                "goals": goals_stats.get("goals", []),
                "total_visitors": goals_stats.get("total_visitors", 0),
                "outbound_links": outbound_links,
                "file_downloads": file_downloads
            }

            # Add comparison data if requested
            if compare:
                if previous is None:
                    period_length = end_date - start_date
                    prev_end_date = start_date - timedelta(seconds=1)
                    previous = (prev_end_date - period_length, prev_end_date)
                prev_start_date, prev_end_date = previous

                timeseries_previous = self._get_timeseries_data(
                    website_id, prev_start_date, prev_end_date, filters,
                    tz=tz, bucket=bucket
                )
                stats['timeseries_previous'] = timeseries_previous

                comparison_data = self._get_comparison_data(
                    website_id, start_date, end_date,
                    total_pageviews or 0, unique_visitors or 0,
                    visit_stats,
                    filters,
                    previous=previous
                )
                stats.update(comparison_data)

            logger.debug(
                f"Dashboard stats generated: {stats['total_pageviews']} pageviews, "
                f"{stats['unique_visitors']} unique visitors"
            )
            return stats

        except Exception:
            self._abort("getting dashboard stats")
            raise

    def _get_timeseries_data(
        self,
        website_id: int,
        start_date: datetime,
        end_date: datetime,
        filters: Optional[FilterSet] = None,
        tz: str = DEFAULT_TIMEZONE,
        bucket: str = "day"
    ) -> List[Dict]:
        """Get pageviews over time (for graph), one point per day in `tz`, or
        per clock hour when `bucket` is 'hour'."""
        try:
            conditions = self._base_conditions(
                website_id, start_date, end_date, filters
            )

            if bucket == "hour":
                return self._hourly_series(conditions, start_date, end_date, tz)

            # A day is a day in the website's zone, so a pageview at 23:30
            # UTC belongs to the next day for a site in Stockholm. Grouped in
            # SQL rather than by adding an offset: the offset changes twice a
            # year, and the database knows when.
            day_of = sql_local_day(Pageview.timestamp, tz)
            results = self.db.query(
                day_of.label('date'),
                func.count(Pageview.id).label('views'),
                func.count(func.distinct(Pageview.visitor_hash)).label('visitors')
            ).filter(
                and_(*conditions)
            ).group_by(day_of)\
             .order_by(day_of).all()

            # Every day in the range, including the ones nobody came. Without
            # them a quiet day vanished from the axis instead of reading 0:
            # the line went straight from the day before to the day after,
            # and the previous period, matched by position, compared the
            # wrong days with each other.
            by_day = {r.date: r for r in results}
            series = []
            # The axis walks calendar dates, which is what keeps a 23 or 25
            # hour day one point wide.
            day = local_date(start_date, tz)
            last_day = local_date(end_date, tz)
            while day <= last_day:
                r = by_day.get(day)
                series.append({
                    "date": day.isoformat(),
                    "views": r.views if r else 0,
                    "visitors": r.visitors if r else 0,
                })
                day += timedelta(days=1)
            return series

        except Exception:
            self._abort("getting timeseries data")
            raise

    def _hourly_series(
        self, conditions: List, start_date: datetime, end_date: datetime, tz: str
    ) -> List[Dict]:
        """One point per clock hour in the zone, empty hours included.

        `date` is the hour's start as wall-clock time with its offset, for
        example 2026-10-25T02:00+02:00. The offset is what tells the two
        02:00 hours apart on the day the clocks go back; that day has 25
        points and the day they go forward has 23, with no 02:00 at all.
        """
        hour_of = sql_local_hour(Pageview.timestamp, tz)
        results = self.db.query(
            hour_of.label('hour'),
            func.count(Pageview.id).label('views'),
            func.count(func.distinct(Pageview.visitor_hash)).label('visitors')
        ).filter(and_(*conditions)).group_by(hour_of).order_by(hour_of).all()

        # Hours are an hour apart as instants, whatever the clock on the wall
        # did in between.
        axis = []
        hour = hour_start(start_date, tz)
        last_hour = hour_start(end_date, tz)
        while hour <= last_hour:
            axis.append(hour)
            hour += timedelta(hours=1)

        totals = [[0, 0] for _ in axis]
        for r in results:
            # Every row's hour is on the axis, except in the handful of zones
            # that move the clock by half an hour, where an hour can start
            # between two points. It is counted in the point before it rather
            # than dropped.
            i = max(bisect_right(axis, as_utc(r.hour)) - 1, 0)
            totals[i][0] += r.views
            totals[i][1] += r.visitors

        zone = ZoneInfo(tz)
        return [
            {
                "date": hour.astimezone(zone).isoformat(timespec="minutes"),
                "views": views,
                "visitors": visitors,
            }
            for hour, (views, visitors) in zip(axis, totals)
        ]

    def _get_comparison_data(
        self,
        website_id: int,
        start_date: datetime,
        end_date: datetime,
        current_pageviews: int,
        current_visitors: int,
        current_visits: Optional[Dict] = None,
        filters: Optional[FilterSet] = None,
        previous: Optional[Tuple[datetime, datetime]] = None
    ) -> Dict:
        """Get comparison data for previous period.

        `previous` is that period, as two instants; without it, the period
        just before of the same length.

        The filters come along. Without them the previous period counted
        everything the current period had filtered out, so the arrow beside a
        filtered number was measuring a different thing from the number it sat
        next to.
        """
        try:
            current_visits = current_visits or {}
            if previous is None:
                period_length = end_date - start_date
                prev_end_date = start_date - timedelta(seconds=1)
                previous = (prev_end_date - period_length, prev_end_date)
            prev_start_date, prev_end_date = previous

            logger.debug(
                f"Calculating comparison: current={start_date} to {end_date}, "
                f"previous={prev_start_date} to {prev_end_date}"
            )

            prev_conditions = self._base_conditions(
                website_id, prev_start_date, prev_end_date, filters
            )

            prev_pageviews = self.db.query(func.count(Pageview.id)).filter(
                and_(*prev_conditions)
            ).scalar() or 0

            prev_visitors = self.db.query(
                func.count(distinct(Pageview.visitor_hash))
            ).filter(and_(*prev_conditions)).scalar() or 0

            prev_visits = self._get_visit_stats(
                prev_conditions,
                self._range_conditions(website_id, prev_start_date, prev_end_date),
            )

            def calculate_change(current: float, previous: float) -> Optional[float]:
                if previous == 0:
                    if current == 0:
                        return 0.0
                    return 100.0
                return ((current - previous) / previous) * 100

            pageviews_change = calculate_change(current_pageviews, prev_pageviews)
            visitors_change = calculate_change(current_visitors, prev_visitors)

            current_avg = current_pageviews / current_visitors if current_visitors > 0 else 0
            prev_avg = prev_pageviews / prev_visitors if prev_visitors > 0 else 0
            avg_views_change = calculate_change(
                int(current_avg * 100),
                int(prev_avg * 100)
            )

            def change_in(key: str) -> Optional[float]:
                value = calculate_change(
                    current_visits.get(key, 0) or 0, prev_visits.get(key, 0) or 0
                )
                return round(value, 1) if value is not None else None

            comparison = {
                "comparison": {
                    "pageviews_change": round(pageviews_change, 1) if pageviews_change is not None else None,
                    "visitors_change": round(visitors_change, 1) if visitors_change is not None else None,
                    "avg_views_change": round(avg_views_change, 1) if avg_views_change is not None else None,
                    "visits_change": change_in("total_visits"),
                    "views_per_visit_change": change_in("views_per_visit"),
                    # Rising is worse here, which the template has to know: an
                    # arrow that turns green when more people leave immediately
                    # is worse than no arrow.
                    "bounce_rate_change": change_in("bounce_rate"),
                    "visit_duration_change": change_in("avg_visit_seconds"),
                    "prev_pageviews": prev_pageviews,
                    "prev_visitors": prev_visitors
                }
            }

            logger.debug(
                f"Comparison calculated: pageviews {pageviews_change}%, "
                f"visitors {visitors_change}%"
            )

            return comparison

        except Exception as e:
            # A fallback that is meant: the arrows are decoration on numbers
            # already computed, so losing them degrades the page without
            # misstating anything. The rollback is what keeps it harmless;
            # without it the page's next query would fail on the aborted
            # transaction.
            logger.error(f"Error calculating comparison data: {e}", exc_info=True)
            self.db.rollback()
            return {
                "comparison": {
                    "pageviews_change": None,
                    "visitors_change": None,
                    "avg_views_change": None,
                    "visits_change": None,
                    "views_per_visit_change": None,
                    "bounce_rate_change": None,
                    "visit_duration_change": None,
                    "prev_pageviews": 0,
                    "prev_visitors": 0
                }
            }

    #: How far back the live card's minute bars reach (#206).
    LIVE_MINUTES = 30

    def _pageviews_per_minute(self, website_id: int, now: datetime) -> List[int]:
        """Pageviews in each of the last LIVE_MINUTES minutes, oldest first,
        the current minute last and still filling."""
        this_minute = now.replace(second=0, microsecond=0)
        first = this_minute - timedelta(minutes=self.LIVE_MINUTES - 1)
        minute = func.date_trunc('minute', Pageview.timestamp)
        rows = self.db.query(minute, func.count(Pageview.id)).filter(
            Pageview.website_id == website_id,
            Pageview.timestamp >= first,
            counted(website_id),
        ).group_by(minute).all()
        counts = {as_utc(m).replace(second=0, microsecond=0): n for m, n in rows}
        return [counts.get(first + timedelta(minutes=i), 0) for i in range(self.LIVE_MINUTES)]

    def get_realtime_stats(
        self,
        website_id: int
    ) -> Dict:
        """Get realtime analytics (current visitors and recent activity)."""
        logger.info(f"Getting realtime stats: website_id={website_id}")

        try:
            now = datetime.now(timezone.utc)
            five_minutes_ago = now - timedelta(minutes=5)
            one_hour_ago = now - timedelta(hours=1)

            current_visitors = self.db.query(
                func.count(distinct(Pageview.visitor_hash))
            ).filter(
                and_(
                    Pageview.website_id == website_id,
                    Pageview.timestamp >= five_minutes_ago,
                    counted(website_id)
                )
            ).scalar()

            recent_pageviews = self.db.query(func.count(Pageview.id)).filter(
                and_(
                    Pageview.website_id == website_id,
                    Pageview.timestamp >= one_hour_ago,
                    counted(website_id)
                )
            ).scalar()

            # Bounded to the last hour: without a time filter this returned the
            # 50 most recent pageviews EVER and presented them as "live".
            live_visitors_query = self.db.query(
                Pageview.country,
                Pageview.path,
                Pageview.timestamp
            ).filter(
                and_(
                    Pageview.website_id == website_id,
                    Pageview.timestamp >= one_hour_ago,
                    counted(website_id)
                )
            ).order_by(Pageview.timestamp.desc())\
             .limit(50)\
             .all()

            live_visitors = [
                {
                    "country": v.country,
                    "path": v.path,
                    "timestamp": v.timestamp.isoformat() if v.timestamp else None
                } for v in live_visitors_query
            ]

            stats = {
                "current_visitors": current_visitors or 0,
                "recent_pageviews": recent_pageviews or 0,
                "live_visitors": live_visitors,
                "per_minute": self._pageviews_per_minute(website_id, now),
            }

            logger.debug(
                f"Realtime stats: {stats['current_visitors']} current visitors, "
                f"{stats['recent_pageviews']} recent pageviews"
            )
            return stats

        except Exception:
            self._abort("getting realtime stats")
            raise
