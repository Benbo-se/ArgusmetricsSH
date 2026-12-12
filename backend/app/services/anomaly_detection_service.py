"""
Anomaly Detection Service - rule-based traffic analysis.

Detects unusual patterns in analytics data:
- Traffic spikes
- Geographic anomalies
- Bot attacks
- Referrer spam
- A surge of visitors who do nothing (#298)
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from sqlalchemy.orm import Session
from sqlalchemy import func, and_

from app.models.pageview import Pageview
from app.services.filters import counted
from app.models.website import Website
from app.models.user import User

logger = logging.getLogger(__name__)

# A surge of visitors who do nothing (#298). All three have to hold.
#: How many times the earlier period's visitors the later one must reach.
SURGE_FACTOR = 3.0
#: Below this many visitors a tripling is a handful of people, not a pattern.
SURGE_MIN_VISITORS = 50
#: The share of them that opened one page and never scrolled. An ordinary
#: site sits around a half; the flood this was written after sat at 0.99.
SURGE_IDLE_SHARE = 0.85


#: A country under this share of a week's pageviews is a rare one (#217).
RARE_SHARE = 5.0
#: Pageviews the week before must hold for a country to be called rare.
MIN_WEEK = 100


class AnomalyDetectionService:
    """Service for detecting anomalies in analytics data."""

    def __init__(self, db: Session):
        """
        Initialize anomaly detection service.

        Args:
            db: Database session
        """
        self.db = db

    def _get_baseline_metrics(
        self,
        website_id: int,
        hours: int = 24
    ) -> Dict[str, float]:
        """
        Calculate baseline metrics for comparison.

        Args:
            website_id: Website ID
            hours: Hours to look back for baseline

        Returns:
            dict: Baseline metrics (avg pageviews/hour, unique countries, etc.)
        """
        now = datetime.now(timezone.utc)
        baseline_start = now - timedelta(hours=hours)

        # Get baseline pageview count
        baseline_count = self.db.query(func.count(Pageview.id)).filter(
            Pageview.website_id == website_id,
            counted(website_id),
            Pageview.timestamp >= baseline_start
        ).scalar() or 0

        # Calculate average pageviews per hour
        avg_pageviews_per_hour = baseline_count / hours if hours > 0 else 0

        # Get unique countries in baseline period
        unique_countries = self.db.query(func.count(func.distinct(Pageview.country))).filter(
            Pageview.website_id == website_id,
            counted(website_id),
            Pageview.timestamp >= baseline_start,
            Pageview.country.isnot(None)
        ).scalar() or 0

        # Get top referrers
        top_referrers = self.db.query(
            Pageview.referrer,
            func.count(Pageview.id).label('count')
        ).filter(
            Pageview.website_id == website_id,
            counted(website_id),
            Pageview.timestamp >= baseline_start,
            Pageview.referrer.isnot(None)
        ).group_by(Pageview.referrer).order_by(func.count(Pageview.id).desc()).limit(10).all()

        return {
            'avg_pageviews_per_hour': avg_pageviews_per_hour,
            'total_pageviews': baseline_count,
            'unique_countries': unique_countries,
            'top_referrers': [r.referrer for r in top_referrers]
        }

    def detect_traffic_spike(
        self,
        website_id: int,
        threshold_multiplier: float = 3.0
    ) -> Optional[Dict]:
        """
        Detect traffic spikes (sudden increase in pageviews).

        Args:
            website_id: Website ID
            threshold_multiplier: How many times normal traffic to trigger alert

        Returns:
            dict: Anomaly details if detected, None otherwise
        """
        # Get baseline (last 24 hours average)
        baseline = self._get_baseline_metrics(website_id, hours=24)

        # Get current hour traffic
        now = datetime.now(timezone.utc)
        hour_start = now.replace(minute=0, second=0, microsecond=0)

        current_hour_count = self.db.query(func.count(Pageview.id)).filter(
            Pageview.website_id == website_id,
            counted(website_id),
            Pageview.timestamp >= hour_start
        ).scalar() or 0

        # Exclude the current hour from the baseline (it contains the very
        # spike being measured) and require a real history: a brand-new site
        # whose only traffic is this hour would otherwise compute
        # baseline = N/24 and flag its own first visitors as a ~24x spike.
        baseline_count_excl = max(0, baseline['total_pageviews'] - current_hour_count)
        baseline_avg = baseline_count_excl / 24
        if baseline_count_excl < 24:
            return None

        # Check if current traffic exceeds threshold
        if baseline_avg > 0:
            spike_ratio = current_hour_count / baseline_avg

            if spike_ratio >= threshold_multiplier:
                return {
                    'type': 'traffic_spike',
                    'severity': 'high' if spike_ratio >= 5.0 else 'medium',
                    'current_pageviews': current_hour_count,
                    'baseline_avg': round(baseline_avg, 2),
                    'spike_ratio': round(spike_ratio, 2),
                    'message': f"Traffic spike detected: {int(spike_ratio)}x normal volume",
                    'timestamp': now.isoformat()
                }

        return None

    def detect_geographic_anomaly(
        self,
        website_id: int
    ) -> Optional[Dict]:
        """A country that is rarely here carrying most of this hour (#217).

        It used to flag any country with half the hour's traffic, so a
        Swedish site was "unusual traffic from SE" every hour of the day. Now
        the country also has to be rare: under RARE_SHARE of the pageviews in
        the seven days before this hour. At least ten pageviews this hour, so
        a quiet night with three visits is not an event.
        """
        now = datetime.now(timezone.utc)
        hour_start = now.replace(minute=0, second=0, microsecond=0)
        week_start = hour_start - timedelta(days=7)

        def by_country(start, end):
            return dict(self.db.query(Pageview.country, func.count(Pageview.id)).filter(
                Pageview.website_id == website_id,
                counted(website_id),
                Pageview.timestamp >= start,
                Pageview.timestamp < end,
                Pageview.country.isnot(None),
            ).group_by(Pageview.country).all())

        current = by_country(hour_start, now + timedelta(seconds=1))
        total_this_hour = sum(current.values())
        if not total_this_hour:
            return None
        country, count = max(current.items(), key=lambda item: item[1])
        share = count / total_this_hour * 100
        if count < 10 or share < 50:
            return None
        before = by_country(week_start, hour_start)
        total_before = sum(before.values())
        # Without a week to compare with, every country is new: a site's
        # first busy hour is not an anomaly.
        if total_before < MIN_WEEK:
            return None
        usual = before.get(country, 0) / total_before * 100
        if usual >= RARE_SHARE:
            return None
        return {
            'type': 'geographic_anomaly',
            'severity': 'medium',
            'country': country,
            'percentage': round(share, 1),
            'usual_percentage': round(usual, 1),
            'pageviews': count,
            'message': (
                f"Unusual traffic from {country}: {int(share)}% of this hour, "
                f"against {usual:.0f}% over the past week"
            ),
            'timestamp': now.isoformat()
        }

    def detect_bot_attack(
        self,
        website_id: int
    ) -> Optional[Dict]:
        """
        Detect potential bot attacks (repeated requests from same IP/visitor).

        Args:
            website_id: Website ID

        Returns:
            dict: Anomaly details if detected, None otherwise
        """
        # Get current hour
        now = datetime.now(timezone.utc)
        hour_start = now.replace(minute=0, second=0, microsecond=0)

        # Find visitors with excessive pageviews
        suspicious_visitors = self.db.query(
            Pageview.visitor_hash,
            func.count(Pageview.id).label('count')
        ).filter(
            Pageview.website_id == website_id,
            counted(website_id),
            Pageview.timestamp >= hour_start,
            Pageview.visitor_hash.isnot(None)
        ).group_by(Pageview.visitor_hash).having(
            func.count(Pageview.id) > 50  # More than 50 pageviews/hour is suspicious
        ).all()

        if suspicious_visitors:
            top_bot = max(suspicious_visitors, key=lambda x: x.count)

            return {
                'type': 'bot_attack',
                'severity': 'high',
                'visitor_count': len(suspicious_visitors),
                'top_bot_pageviews': top_bot.count,
                'message': f"Potential bot attack: {len(suspicious_visitors)} visitors with >50 pageviews/hour",
                'timestamp': now.isoformat()
            }

        return None

    def detect_referrer_spam(
        self,
        website_id: int
    ) -> Optional[Dict]:
        """
        Detect referrer spam (suspicious referrer patterns).

        Args:
            website_id: Website ID

        Returns:
            dict: Anomaly details if detected, None otherwise
        """
        # Get current hour referrers
        now = datetime.now(timezone.utc)
        hour_start = now.replace(minute=0, second=0, microsecond=0)

        # Common spam referrer patterns
        spam_patterns = [
            '.ru/', 'semalt', 'buttons-for-website', 'free-share-buttons',
            'get-free-traffic', 'social-buttons', 'event-tracking'
        ]

        # Check for spam referrers
        for pattern in spam_patterns:
            spam_count = self.db.query(func.count(Pageview.id)).filter(
                Pageview.website_id == website_id,
                counted(website_id),
                Pageview.timestamp >= hour_start,
                Pageview.referrer.ilike(f'%{pattern}%')
            ).scalar() or 0

            if spam_count >= 10:
                return {
                    'type': 'referrer_spam',
                    'severity': 'low',
                    'pattern': pattern,
                    'count': spam_count,
                    'message': f"Referrer spam detected: {spam_count} pageviews from suspicious source",
                    'timestamp': now.isoformat()
                }

        return None

    def _visitors_and_idle(
        self, website_id: int, start: datetime, end: datetime
    ) -> Tuple[int, int]:
        """How many visitors a period had, and how many of them did nothing.

        Nothing means one pageview, no scroll depth on it and no report from
        the tracker that anyone touched the page: it was opened and that was
        all. It is counted per visitor inside the period,
        from columns every row already has, so it follows nobody over time.
        """
        per_visitor = (
            self.db.query(
                func.count(Pageview.id).label("views"),
                func.max(Pageview.scroll_depth).label("depth"),
                func.bool_or(Pageview.engaged).label("engaged"),
            )
            .filter(
                Pageview.website_id == website_id,
                counted(website_id),
                Pageview.timestamp >= start,
                Pageview.timestamp < end,
            )
            .group_by(Pageview.visitor_hash)
            .subquery()
        )
        row = self.db.query(
            func.count().label("visitors"),
            func.count().filter(
                and_(
                    per_visitor.c.views == 1,
                    per_visitor.c.depth.is_(None),
                    per_visitor.c.engaged.isnot(True),
                )
            ).label("idle"),
        ).select_from(per_visitor).one()
        return int(row.visitors or 0), int(row.idle or 0)

    def detect_idle_surge(self, website_id: int) -> Optional[Dict]:
        """Many more visitors than before, nearly all of whom did nothing.

        The other checks look at the hour that is running, so traffic that
        arrives evenly, a few an hour from addresses used once each, passes
        every one of them while the week's total grows twentyfold. This one
        compares whole periods: the last seven days with the seven before,
        and the last day with an average day of the week before it, so that
        it speaks on the first day and is still speaking on the seventh.

        Growth alone is not a finding. A site that is linked from somewhere
        grows like this too, and its readers scroll and click on. It is the
        two together that mean automated traffic.
        """
        now = datetime.now(timezone.utc)
        day, week = timedelta(days=1), timedelta(days=7)
        periods = (
            # (what to call it, start, earlier start, earlier end, days in the earlier one)
            ("the last 7 days", now - week, now - 2 * week, now - week, 1),
            ("the last 24 hours", now - day, now - day - week, now - day, 7),
        )
        for label, start, earlier_start, earlier_end, divisor in periods:
            visitors, idle = self._visitors_and_idle(website_id, start, now)
            if visitors < SURGE_MIN_VISITORS:
                continue
            idle_share = idle / visitors
            if idle_share < SURGE_IDLE_SHARE:
                continue
            earlier, _ = self._visitors_and_idle(website_id, earlier_start, earlier_end)
            usual = earlier / divisor
            # A site with no history cannot triple, and fifty idle visitors
            # out of nowhere are worth saying. One stands in for none.
            if visitors < SURGE_FACTOR * max(usual, 1.0):
                continue

            countries = [
                row.country
                for row in self.db.query(Pageview.country)
                .filter(
                    Pageview.website_id == website_id,
                    counted(website_id),
                    Pageview.timestamp >= start,
                    Pageview.country.isnot(None),
                )
                .group_by(Pageview.country)
                .order_by(func.count(func.distinct(Pageview.visitor_hash)).desc(), Pageview.country)
                .limit(3)
            ]
            before = "the 7 days before" if divisor == 1 else "a usual day"
            growth = (
                f"{visitors / usual:.0f} times {before} ({round(usual):,})"
                if usual >= 1 else f"up from almost none on {before}"
            )
            message = (
                f"{visitors:,} visitors in {label}, {growth}. "
                f"{idle_share:.0%} of them opened one page and did nothing on it, "
                "which is what automated traffic looks like."
            )
            if countries:
                message += f" Most came from {', '.join(countries)}."
            return {
                'type': 'idle_surge',
                'severity': 'high',
                'period': label,
                'visitors': visitors,
                'usual_visitors': round(usual, 1),
                'idle_share': round(idle_share, 3),
                'countries': countries,
                'message': message,
                'timestamp': now.isoformat(),
            }
        return None

    def run_all_detections(
        self,
        website_id: int,
        user: User
    ) -> List[Dict]:
        """
        Run all anomaly detection checks.

        Args:
            website_id: Website ID
            user: User making the request

        Returns:
            list: List of detected anomalies
        """
        anomalies = []

        # Run all detection methods
        detections = [
            self.detect_idle_surge(website_id),
            self.detect_traffic_spike(website_id),
            self.detect_geographic_anomaly(website_id),
            self.detect_bot_attack(website_id),
            self.detect_referrer_spam(website_id)
        ]

        # Collect all detected anomalies
        for anomaly in detections:
            if anomaly:
                anomalies.append(anomaly)

        logger.info(f"Anomaly detection for website {website_id}: {len(anomalies)} anomalies found")

        return anomalies
