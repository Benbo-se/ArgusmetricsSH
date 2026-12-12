"""
Goals service for creating, tracking, and querying goal conversions.
"""
import logging
from typing import Optional, Dict, List, Tuple
from datetime import datetime, timezone
from sqlalchemy.orm import Session
from sqlalchemy import func, and_, distinct, text

from app.models.pageview import Pageview
from app.models.website import Website
from app.models.goal import Goal, GoalConversion
from app.services.filters import FilterSet, counted, visitor_conditions
from app.utils.security import generate_visitor_hash
from app.services.website_lookup import resolve_tracking_code
from app.services.usage_service import LIMIT_MESSAGE, may_record

logger = logging.getLogger(__name__)


def normalise_path_pattern(pattern: str) -> str:
    """A page goal's pattern as it is stored: "/thanks", "/order/*/done".

    A path, compared without its query string, where * stands for anything.
    The trailing slash is dropped so "/thanks/" and "/thanks" are one page,
    which is how the same page turns up depending on who linked to it.

    Raises ValueError with a sentence for the person typing, since this is
    what the form shows when it refuses.
    """
    pattern = (pattern or "").strip()
    if not pattern.startswith("/"):
        raise ValueError("A page starts with a slash, like /thanks")
    if "?" in pattern or "#" in pattern:
        raise ValueError("Leave out everything from the ? or # on: a page is compared without it")
    if any(ch.isspace() for ch in pattern):
        raise ValueError("A page cannot contain spaces")
    if len(pattern) > 500:
        raise ValueError("That is longer than a page address can be here (500 characters)")
    while "**" in pattern:
        pattern = pattern.replace("**", "*")
    if len(pattern) > 1:
        pattern = pattern.rstrip("/") or "/"
    return pattern


#: The largest value a goal may carry: what the column holds, rounded down to
#: a figure nobody puts on one conversion by accident.
MAX_GOAL_VALUE = 1_000_000_000


def normalise_goal_value(value, currency) -> Tuple[Optional[float], Optional[str]]:
    """A goal's value and currency as they are stored: both, or neither.

    A value is rounded to cents, and a currency is three letters, upper
    case. Raises ValueError with a sentence for the form, as
    normalise_path_pattern does.
    """
    currency = (currency or "").strip().upper() or None
    if value is None:
        # A currency alone means nothing; it goes with the value it was for.
        return None, None
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError("A value is a number, like 500")
    value = round(float(value), 2)
    if value <= 0:
        raise ValueError("A value is more than zero. Leave it empty for a goal with no value")
    if value > MAX_GOAL_VALUE:
        raise ValueError("That is more than one conversion can be worth here (1,000,000,000)")
    if currency is None:
        raise ValueError("Give the currency the value is in, like SEK or EUR")
    if len(currency) != 3 or not currency.isascii() or not currency.isalpha():
        raise ValueError("A currency is three letters, like SEK or EUR")
    return value, currency


#: How many properties one goal may require of its event.
MAX_EVENT_PROPERTIES = 5


def property_text(value) -> str:
    """An event property as the text a goal compares it with.

    A goal's form takes text, and the tracker sends whatever JSON the site
    wrote: "pro", 5, 5.0, true. So both sides are compared as text, with a
    boolean spelled the way JSON spells it and a whole float without its
    ".0", so that a goal on "5" matches 5 and 5.0 alike.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if value is None:
        return "null"
    return str(value)


def normalise_event_properties(value) -> Optional[Dict[str, str]]:
    """The properties a goal requires, as stored: {"plan": "pro"}, or None.

    Keys and values are trimmed; values become text (property_text). An
    empty object is no requirement. Raises ValueError with a sentence for
    the form.
    """
    if not value:
        return None
    if not isinstance(value, dict):
        raise ValueError("Properties are pairs of a name and a value")
    kept: Dict[str, str] = {}
    for key, raw in value.items():
        key = str(key).strip()
        if not key:
            raise ValueError("A property needs a name")
        if len(key) > 100:
            raise ValueError("A property name is at most 100 characters")
        if isinstance(raw, (dict, list)):
            raise ValueError(f"The value of {key[:40]} is one value, not a list or an object")
        text_value = property_text(raw).strip() if not isinstance(raw, str) else raw.strip()
        if not text_value:
            raise ValueError(f"Give {key[:40]} a value")
        if len(text_value) > 500:
            raise ValueError(f"The value of {key[:40]} is at most 500 characters")
        kept[key] = text_value
    if len(kept) > MAX_EVENT_PROPERTIES:
        raise ValueError(f"A goal requires at most {MAX_EVENT_PROPERTIES} properties")
    return kept


def event_matches(required: Optional[Dict[str, str]], properties: Optional[Dict]) -> bool:
    """Whether an event's properties carry every pair a goal requires."""
    if not required:
        return True
    if not isinstance(properties, dict):
        return False
    return all(
        key in properties and property_text(properties[key]) == wanted
        for key, wanted in required.items()
    )


def goal_worth(goal, conversions: int) -> Optional[float]:
    """Conversions times the goal's value, or None for a goal without one."""
    if goal.value is None:
        return None
    return round(float(goal.value) * conversions, 2)


def goal_names(db: Session, website_id: int, filters: Optional[FilterSet]) -> Dict[str, str]:
    """The names of the goals a page is filtered on, by id as the filter holds it.

    For the chip, which would otherwise read "Goal is 12". Empty, and no
    query, when no goal is filtered on. A goal of another website is not
    found, and the chip says so rather than naming it.
    """
    wanted = {
        int(f.value) for f in (filters.filters if filters else ())
        if f.dimension == "goal" and f.value.isascii() and f.value.isdigit() and len(f.value) <= 9
    }
    if not wanted:
        return {}
    rows = db.query(Goal.id, Goal.name).filter(
        Goal.website_id == website_id, Goal.id.in_(wanted)
    ).all()
    return {str(goal_id): name for goal_id, name in rows}


#: The pattern as a LIKE pattern, in SQL, so matching a pageview against every
#: page goal of its website is one statement. Backslash, % and _ are escaped
#: before * becomes %: a goal on /50%_off must not match /50xyoff.
_PATTERN_AS_LIKE = (
    "replace(replace(replace(replace(g.path_pattern,"
    " '\\', '\\\\'), '%', '\\%'), '_', '\\_'), '*', '%')"
)


def record_page_goals(db: Session, website_id: int, path: str, visitor_hash: str) -> int:
    """Record a conversion for every page goal this pageview reaches.

    One INSERT ... SELECT, so a website with no page goals pays one statement
    and no round trip of rows. Called inside the pageview's transaction, in
    the tracking context, which may read the website's goals and insert its
    conversions and nothing else.

    Every matching pageview is a conversion, as every matching event is: a
    reload of the thank-you page is two conversions by one converter, and the
    rate counts converters.
    """
    page = (path or "").partition("?")[0].partition("#")[0]
    if len(page) > 1:
        page = page.rstrip("/") or "/"
    if not page.startswith("/"):
        return 0
    result = db.execute(
        text(
            "INSERT INTO goal_conversions (goal_id, website_id, visitor_hash, timestamp)"
            " SELECT g.id, g.website_id, :visitor, :at FROM goals g"
            " WHERE g.website_id = :website AND g.path_pattern IS NOT NULL"
            f"   AND :page LIKE {_PATTERN_AS_LIKE} ESCAPE '\\'"
        ),
        {
            "visitor": visitor_hash,
            "at": datetime.now(timezone.utc),
            "website": website_id,
            "page": page,
        },
    )
    return result.rowcount or 0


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
        #: The goals the last record_goal_conversion converted.
        self.converted_goal_ids: List[int] = []

    def _generate_visitor_hash(self, ip_address: str, user_agent: str, website_domain: str) -> str:
        return generate_visitor_hash(ip_address, user_agent, website_domain)

    def create_goal(
        self,
        website_id: int,
        name: str,
        event_name: Optional[str] = None,
        path_pattern: Optional[str] = None,
        value: Optional[float] = None,
        currency: Optional[str] = None,
        event_properties: Optional[Dict[str, str]] = None,
        daily_target: Optional[int] = None,
    ) -> Optional[Goal]:
        """Create a new goal for a website: an event, or a page.

        Returns None when the website already has a goal on the same event or
        the same page. `path_pattern` is expected normalised.
        """
        logger.info(
            f"Creating goal: website_id={website_id}, name={name}, "
            f"event={event_name}, page={path_pattern}"
        )

        try:
            if path_pattern is not None:
                existing = self.db.query(Goal).filter(
                    Goal.website_id == website_id, Goal.path_pattern == path_pattern
                ).first()
            else:
                # One event may carry several goals, each requiring other
                # properties; the same event with the same requirement twice
                # would count every conversion twice.
                existing = next((
                    g for g in self.db.query(Goal).filter(
                        Goal.website_id == website_id, Goal.event_name == event_name
                    )
                    if (g.event_properties or None) == (event_properties or None)
                ), None)

            if existing:
                logger.warning(
                    f"Goal on '{path_pattern or event_name}' already exists"
                )
                return None

            goal = Goal(
                website_id=website_id,
                name=name,
                event_name=None if path_pattern is not None else event_name,
                path_pattern=path_pattern,
                value=value,
                currency=currency if value is not None else None,
                event_properties=None if path_pattern is not None else (event_properties or None),
                daily_target=daily_target,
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
        properties: Optional[Dict] = None,
    ) -> Tuple[bool, str]:
        """Record a conversion for every goal on this event that it reaches.

        A goal on the event's name converts when the event carries every
        property the goal requires (event_matches); a goal requiring none
        converts on every event of the name. The ids of the goals converted
        are left in `converted_goal_ids` for the live dashboards.

        `visitor_hash`, when given, is used as it is: see record_custom_event.
        """
        self.converted_goal_ids = []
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

            named = self.db.query(Goal).filter(
                Goal.website_id == website.id,
                Goal.event_name == event_name
            ).order_by(Goal.id).all()

            if not named:
                logger.warning(f"Goal not found: event_name={event_name}")
                return False, "Goal not found"

            reached = [g for g in named if event_matches(g.event_properties, properties)]
            if not reached:
                return False, "No goal on this event asks for these properties"

            now = datetime.now(timezone.utc)
            for goal in reached:
                self.db.add(GoalConversion(
                    goal_id=goal.id,
                    website_id=website.id,
                    visitor_hash=visitor_hash,
                    timestamp=now,
                ))
            self.db.commit()
            self.converted_goal_ids = [g.id for g in reached]

            logger.info(f"Goal conversion recorded: goals={self.converted_goal_ids}, event={event_name}")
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
                    "path_pattern": goal.path_pattern,
                    "event_properties": goal.event_properties,
                    "conversions": row["conversions"],
                    "converters": row["converters"],
                    "conversion_rate": row["rate"],
                    "value": float(goal.value) if goal.value is not None else None,
                    "currency": goal.currency,
                    "worth": goal_worth(goal, row["conversions"]),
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
