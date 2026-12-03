"""
Goals service for creating, tracking, and querying goal conversions.
"""
import logging
from typing import Optional, Dict, List, Tuple
from datetime import datetime, timezone
from sqlalchemy.orm import Session
from sqlalchemy import func, and_, distinct

from app.models.pageview import Pageview
from app.models.website import Website
from app.models.goal import Goal, GoalConversion
from app.services.filters import FilterSet, counted, visitor_conditions
from app.utils.security import generate_visitor_hash
from app.services.website_lookup import resolve_tracking_code
from app.services.usage_service import LIMIT_MESSAGE, may_record

logger = logging.getLogger(__name__)


def goal_conversion_stats(
    db: Session,
    website_id: int,
    start_date: datetime,
    end_date: Optional[datetime] = None,
    filters: Optional[FilterSet] = None,
) -> Dict:
    """Visitors, and per goal the conversions, converters and conversion rate.

    The one definition behind every conversion rate shown: the share of the
    period's unique visitors who converted at least once. That cannot pass
    100%, where conversions divided by visitors can (one visitor ordering
    twice is two conversions). end_date None means no upper bound.

    Returns {"visitors": int, "goals": {goal_id: {"conversions", "converters",
    "rate"}}} with a rate in percent to one decimal. Goals with no
    conversions in the period are absent.

    With `filters`, both halves of the rate are narrowed the same way: the
    visitors are the ones with a matching pageview, and the conversions are
    theirs. Narrowing only one of them gives a rate of the filtered few over
    everybody, or of everybody over the filtered few.
    """
    # The visitors a rate is a share of are the visitors the dashboard counts.
    visitor_filters = [
        Pageview.website_id == website_id,
        Pageview.timestamp >= start_date,
        counted(website_id),
    ]
    conversion_filters = [
        GoalConversion.website_id == website_id,
        GoalConversion.timestamp >= start_date,
    ]
    if end_date is not None:
        visitor_filters.append(Pageview.timestamp <= end_date)
        conversion_filters.append(GoalConversion.timestamp <= end_date)
    if filters:
        visitor_filters.extend(filters.conditions())
        conversion_filters.extend(visitor_conditions(
            filters, GoalConversion.visitor_hash, website_id, start_date, end_date
        ))

    visitors = db.query(
        func.count(distinct(Pageview.visitor_hash))
    ).filter(and_(*visitor_filters)).scalar() or 0

    rows = db.query(
        GoalConversion.goal_id,
        func.count(GoalConversion.id),
        func.count(distinct(GoalConversion.visitor_hash)),
    ).filter(and_(*conversion_filters)).group_by(GoalConversion.goal_id).all()

    goals = {
        goal_id: {
            "conversions": conversions,
            "converters": converters,
            # Held at 100: a conversion the server API reported without a
            # visitor is a converter no pageview counted, and enough of them
            # would otherwise make more converters than visitors.
            "rate": min(round(converters / visitors * 100, 1), 100.0) if visitors else 0.0,
        }
        for goal_id, conversions, converters in rows
    }
    return {"visitors": visitors, "goals": goals}


def goal_revenue(
    db: Session,
    website_id: int,
    start_date: datetime,
    end_date: Optional[datetime],
    currency: Optional[str] = None,
    filters: Optional[FilterSet] = None,
) -> Dict[int, Dict]:
    """Per goal, what the visitors who reached it went on to spend.

    A goal has no price. What it has is the visitors who converted, and an
    order carries the same hash a conversion does, so the orders of a goal
    are the orders of its converters in the period: net of refunds, in one
    currency, each order counted by its transaction. The same join the
    campaign report makes from a campaign's visitors.

    It is not the goal's worth in any stricter sense. A visitor who reached
    two goals and ordered once is in both goals' figures, and somebody who
    signed up on Monday and ordered on Wednesday is two visitors, as
    everywhere here. The page says so beside the figure.

    Without `currency` it is the one the website sells the most orders in,
    the revenue page's rule (EcommerceService.resolve_currency), chosen
    inside the same statement: the goals page has a budget of queries and
    this is one of them, not two.

    Returns {goal_id: {"orders": int, "revenue": float, "currency": str}},
    with goals whose converters ordered nothing absent.
    """
    from app.models.ecommerce_event import EcommerceEvent
    from sqlalchemy import case, select
    from sqlalchemy.orm import aliased

    if currency:
        chosen = currency.upper()
    else:
        sold = aliased(EcommerceEvent)
        chosen = (
            select(sold.currency)
            .where(sold.website_id == website_id, sold.event_type == "purchase")
            .group_by(sold.currency)
            .order_by(func.count(sold.id).desc(), sold.currency)
            .limit(1)
            .scalar_subquery()
        )

    converted = [
        GoalConversion.website_id == website_id,
        GoalConversion.timestamp >= start_date,
    ]
    ordered = [
        EcommerceEvent.website_id == website_id,
        EcommerceEvent.timestamp >= start_date,
        EcommerceEvent.event_type.in_(("purchase", "refund")),
        EcommerceEvent.currency == chosen,
        EcommerceEvent.revenue.isnot(None),
    ]
    if end_date is not None:
        converted.append(GoalConversion.timestamp <= end_date)
        ordered.append(EcommerceEvent.timestamp <= end_date)
    converted.extend(visitor_conditions(
        filters, GoalConversion.visitor_hash, website_id, start_date, end_date
    ))

    # One row per goal and converter: converting three times is still one
    # person's orders, once.
    converters = (
        select(GoalConversion.goal_id, GoalConversion.visitor_hash)
        .where(and_(*converted))
        .distinct()
        .subquery()
    )
    is_purchase = EcommerceEvent.event_type == "purchase"
    rows = db.execute(
        select(
            converters.c.goal_id,
            func.count(distinct(case((is_purchase, EcommerceEvent.transaction_id)))),
            func.sum(case((is_purchase, EcommerceEvent.revenue), else_=-EcommerceEvent.revenue)),
            func.max(EcommerceEvent.currency),
        )
        .select_from(converters.join(
            EcommerceEvent,
            and_(EcommerceEvent.visitor_hash == converters.c.visitor_hash, *ordered),
        ))
        .group_by(converters.c.goal_id)
    ).all()
    return {
        goal_id: {"orders": orders or 0, "revenue": float(revenue or 0), "currency": currency}
        for goal_id, orders, revenue, currency in rows
    }


class GoalsService:
    """Service for goal CRUD and conversion tracking."""

    def __init__(self, db: Session):
        self.db = db

    def _generate_visitor_hash(self, ip_address: str, user_agent: str, website_domain: str) -> str:
        return generate_visitor_hash(ip_address, user_agent, website_domain)

    def create_goal(
        self,
        website_id: int,
        name: str,
        event_name: str
    ) -> Optional[Goal]:
        """Create a new goal for a website."""
        logger.info(f"Creating goal: website_id={website_id}, name={name}, event={event_name}")

        try:
            existing = self.db.query(Goal).filter(
                Goal.website_id == website_id,
                Goal.event_name == event_name
            ).first()

            if existing:
                logger.warning(f"Goal with event_name '{event_name}' already exists")
                return None

            goal = Goal(
                website_id=website_id,
                name=name,
                event_name=event_name
            )

            self.db.add(goal)
            self.db.commit()
            self.db.refresh(goal)

            logger.info(f"Goal created: id={goal.id}, name={name}")
            return goal

        except Exception as e:
            self.db.rollback()
            logger.error(f"Error creating goal: {e}", exc_info=True)
            return None

    def record_goal_conversion(
        self,
        tracking_code: str,
        event_name: str,
        ip_address: str,
        user_agent: str,
        visitor_hash: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Record a goal conversion event.

        `visitor_hash`, when given, is used as it is: see record_custom_event.
        """
        logger.info(f"Recording goal conversion: tracking_code={tracking_code}, event={event_name}")

        try:
            # Resolved through a SECURITY DEFINER function, so the tracking
            # context needs no read access to websites at all. See
            # app/services/website_lookup.py.
            website = resolve_tracking_code(self.db, tracking_code)
            if website and not website.is_active:
                website = None

            if not website:
                logger.warning(f"Invalid tracking code: {tracking_code}")
                return False, "Invalid tracking code"


            # Per-account monthly limit. Checked after resolving so an invalid
            # code and a full account are reported differently, and before
            # writing so a refused event costs nothing.
            if not may_record(self.db, website.owner_email):
                return False, LIMIT_MESSAGE

            if not website.is_verified:
                logger.warning(
                    f"Domain not verified for website {website.id} ({website.domain}). "
                    f"Blocking goal conversion until owner verifies DNS record."
                )
                return False, "Domain not verified"

            if visitor_hash is None:
                visitor_hash = self._generate_visitor_hash(ip_address, user_agent, website.domain)

            goal = self.db.query(Goal).filter(
                Goal.website_id == website.id,
                Goal.event_name == event_name
            ).first()

            if not goal:
                logger.warning(f"Goal not found: event_name={event_name}")
                return False, "Goal not found"

            conversion = GoalConversion(
                goal_id=goal.id,
                website_id=website.id,
                visitor_hash=visitor_hash,
                timestamp=datetime.now(timezone.utc)
            )

            self.db.add(conversion)
            self.db.commit()

            logger.info(f"Goal conversion recorded: goal_id={goal.id}, event={event_name}")
            return True, "Conversion recorded"

        except Exception as e:
            self.db.rollback()
            logger.error(f"Error recording goal conversion: {e}", exc_info=True)
            return False, "Failed to record conversion"

    def get_goal_stats(
        self,
        website_id: int,
        start_date: datetime,
        end_date: datetime,
        filters: Optional[FilterSet] = None
    ) -> Dict:
        """Get goal statistics for a website."""
        logger.info(f"Getting goal stats: website_id={website_id}")

        try:
            goals = self.db.query(Goal).filter(
                Goal.website_id == website_id
            ).all()

            shared = goal_conversion_stats(
                self.db, website_id, start_date, end_date, filters
            )
            total_visitors = shared["visitors"]
            quiet = {"conversions": 0, "converters": 0, "rate": 0.0}

            goal_stats = []

            for goal in goals:
                row = shared["goals"].get(goal.id, quiet)
                goal_stats.append({
                    "goal_id": goal.id,
                    "name": goal.name,
                    "event_name": goal.event_name,
                    "conversions": row["conversions"],
                    "converters": row["converters"],
                    "conversion_rate": row["rate"],
                })

            return {
                "goals": goal_stats,
                "total_visitors": total_visitors
            }

        except Exception as e:
            logger.error(f"Error getting goal stats: {e}", exc_info=True)
            return {
                "goals": [],
                "total_visitors": 0
            }

    def get_goals_list(self, website_id: int) -> List[Goal]:
        """Get all goals for a website."""
        try:
            return self.db.query(Goal).filter(
                Goal.website_id == website_id
            ).order_by(Goal.created_at.desc()).all()
        except Exception as e:
            logger.error(f"Error getting goals list: {e}", exc_info=True)
            return []

    def delete_goal(self, goal_id: int, website_id: int) -> bool:
        """Delete a goal and its conversions."""
        try:
            goal = self.db.query(Goal).filter(
                Goal.id == goal_id,
                Goal.website_id == website_id
            ).first()

            if not goal:
                return False

            self.db.delete(goal)
            self.db.commit()
            logger.info(f"Goal deleted: id={goal_id}")
            return True

        except Exception as e:
            self.db.rollback()
            logger.error(f"Error deleting goal: {e}", exc_info=True)
            return False
