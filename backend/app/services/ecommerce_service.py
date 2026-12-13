"""
E-commerce service for recording and retrieving revenue tracking data.

Handles the business logic for:
- Recording e-commerce events (purchases, cart actions, product views)
- Revenue analytics and statistics
- Product performance analytics
- Conversion funnel analysis
- Multi-currency revenue tracking
"""
import logging
from typing import Optional, Dict, List, Tuple
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from sqlalchemy.orm import Session
from sqlalchemy import func, and_, distinct, case, text
from sqlalchemy.exc import IntegrityError
from user_agents import parse

from app.config import settings
from app.models.ecommerce_event import EcommerceEvent
from app.models.ecommerce_item import EcommerceItem
from app.models.website import Website
from app.utils.security import generate_visitor_hash
from app.utils.date_helpers import DEFAULT_TIMEZONE, sql_local_day
from app.services.website_lookup import resolve_tracking_code
from app.services.filters import FilterSet, visitor_conditions
from app.services.usage_service import LIMIT_MESSAGE, may_record

logger = logging.getLogger(__name__)


def _field(line, name):
    """A field of an order line, given as the schema's model or a dict."""
    return line.get(name) if isinstance(line, dict) else getattr(line, name, None)


class EcommerceService:
    """
    Service for handling e-commerce tracking and analytics.

    This service manages revenue tracking and product analytics:
    1. Record e-commerce events (purchases, cart additions, product views)
    2. Generate revenue statistics
    3. Analyze product performance
    4. Calculate conversion funnels
    5. Track revenue over time

    Attributes:
        db: SQLAlchemy database session
    """

    def __init__(self, db: Session):
        """
        Initialize e-commerce service with database session.

        Args:
            db: SQLAlchemy database session for database operations
        """
        self.db = db
        logger.debug("EcommerceService initialized")

    def _generate_visitor_hash(self, ip_address: str, user_agent: str, website_domain: str) -> str:
        return generate_visitor_hash(ip_address, user_agent, website_domain)

    def _detect_device_type(self, user_agent: str) -> str:
        """
        Detect device type from User-Agent.

        Args:
            user_agent: User-Agent string

        Returns:
            str: Device type ('desktop', 'mobile', or 'tablet')
        """
        try:
            ua = parse(user_agent)
            if ua.is_mobile:
                return "mobile"
            elif ua.is_tablet:
                return "tablet"
            else:
                return "desktop"
        except Exception as e:
            logger.warning(f"Failed to parse User-Agent: {e}")
            return "desktop"

    def _detect_browser(self, user_agent: str) -> str:
        """
        Detect browser name from User-Agent string.

        Args:
            user_agent: User-Agent string

        Returns:
            str: Browser name
        """
        try:
            ua = parse(user_agent)
            browser = ua.browser.family

            if "Chrome" in browser:
                return "Chrome"
            elif "Firefox" in browser:
                return "Firefox"
            elif "Safari" in browser:
                return "Safari"
            elif "Edge" in browser:
                return "Edge"
            elif "Opera" in browser:
                return "Opera"
            else:
                return browser if browser else "Unknown"

        except Exception as e:
            logger.warning(f"Failed to detect browser: {e}")
            return "Unknown"

    def _get_country_from_ip(self, ip_address: str) -> Optional[str]:
        """Get country code from IP address.

        Uses the same lookup as pageviews: the configured GeoIP file if there
        is one, otherwise the registry table. Both are local, so no visitor
        address leaves this server. None means Unknown.
        """
        from app.services.analytics_recording_service import AnalyticsRecordingService

        return AnalyticsRecordingService(self.db)._get_country_from_ip(ip_address)

    def record_ecommerce_event(
        self,
        tracking_code: str,
        event_type: str,
        event_name: str,
        ip_address: str,
        user_agent: str,
        transaction_id: Optional[str] = None,
        revenue: Optional[Decimal] = None,
        currency: str = "USD",
        tax: Optional[Decimal] = None,
        shipping: Optional[Decimal] = None,
        product_id: Optional[str] = None,
        product_name: Optional[str] = None,
        product_category: Optional[str] = None,
        product_brand: Optional[str] = None,
        product_variant: Optional[str] = None,
        quantity: int = 1,
        price: Optional[Decimal] = None,
        properties: Optional[Dict] = None,
        utm_source: Optional[str] = None,
        utm_medium: Optional[str] = None,
        utm_campaign: Optional[str] = None,
        utm_content: Optional[str] = None,
        utm_term: Optional[str] = None,
        visitor_hash: Optional[str] = None,
        items: Optional[List] = None,
    ) -> Tuple[bool, str, Optional[int]]:
        """
        Record an e-commerce event.

        Args:
            tracking_code: Website tracking code
            event_type: Type of e-commerce event
            event_name: Custom event name
            ip_address: Visitor's IP address
            user_agent: Visitor's User-Agent string
            transaction_id: Transaction ID (for purchases)
            revenue: Transaction revenue
            currency: ISO 4217 currency code
            tax: Tax amount
            shipping: Shipping cost
            product_id: Product SKU or ID
            product_name: Product name
            product_category: Product category
            product_brand: Product brand
            product_variant: Product variant
            quantity: Product quantity
            price: Product price
            properties: Additional custom properties
            utm_source: UTM source
            utm_medium: UTM medium
            utm_campaign: UTM campaign
            utm_content: UTM content
            utm_term: UTM term
            visitor_hash: Used as it is when given, for a server-side event
                that arrives without a visitor's address and user agent.
                Device, browser and country are then left empty, not guessed.
            items: The order's lines for a purchase of several products
                (#181), each with product fields, quantity and unit price.
                Written to ecommerce_items in the same transaction as the
                purchase, and the purchase row then carries no product of
                its own, so no product is counted twice.

        Returns:
            Tuple[bool, str, Optional[int]]: (success, message, event_id)
        """
        logger.info(f"Recording e-commerce event: tracking_code={tracking_code}, type={event_type}")

        try:
            # Validate tracking code and get website
            # Resolved through a SECURITY DEFINER function, so the tracking
            # context needs no read access to websites at all. See
            # app/services/website_lookup.py.
            website = resolve_tracking_code(self.db, tracking_code)
            if website and not website.is_active:
                website = None

            if not website:
                logger.warning(f"Invalid or inactive tracking code: {tracking_code}")
                return False, "Invalid tracking code", None

            # Security check: Verify domain ownership

            # Per-account monthly limit. Checked after resolving so an invalid
            # code and a full account are reported differently, and before
            # writing so a refused event costs nothing.
            if not may_record(self.db, website.owner_email):
                return False, LIMIT_MESSAGE, None

            if not website.is_verified:
                logger.warning(
                    f"🚫 Domain not verified for website {website.id} ({website.domain}). "
                    f"Blocking e-commerce tracking until owner verifies DNS record."
                )
                return False, "Domain not verified. Please verify domain ownership via DNS before tracking.", None

            # Generate visitor hash
            if visitor_hash is None:
                visitor_hash = self._generate_visitor_hash(ip_address, user_agent, website.domain)

            # Detect device type and browser
            device_type = self._detect_device_type(user_agent) if user_agent else None
            browser = self._detect_browser(user_agent) if user_agent else None

            # Get country from IP
            country = self._get_country_from_ip(ip_address) if ip_address else None

            lines = list(items or []) if event_type == "purchase" else []
            if lines:
                product_id = product_name = product_category = None
                product_brand = product_variant = price = None
                quantity = sum(int(_field(line, "quantity") or 1) for line in lines)

            # Create e-commerce event record
            ecommerce_event = EcommerceEvent(
                website_id=website.id,
                event_type=event_type,
                event_name=event_name,
                transaction_id=transaction_id,
                revenue=revenue,
                currency=currency.upper(),
                tax=tax,
                shipping=shipping,
                product_id=product_id,
                product_name=product_name,
                product_category=product_category,
                product_brand=product_brand,
                product_variant=product_variant,
                quantity=quantity,
                price=price,
                properties=properties,
                visitor_hash=visitor_hash,
                country=country,
                device_type=device_type,
                browser=browser,
                timestamp=datetime.now(timezone.utc),
                utm_source=utm_source,
                utm_medium=utm_medium,
                utm_campaign=utm_campaign,
                utm_content=utm_content,
                utm_term=utm_term
            )

            # Claim the transaction first, in the same transaction as the
            # event. The claim lives in ecommerce_transactions rather than in
            # a unique index on this table, because a hypertable cannot carry
            # a unique index that leaves out the partitioning column, and
            # putting the timestamp in it would let the same purchase count
            # twice at different times.
            #
            # One transaction, one commit, deliberately: claiming and
            # committing separately would mean a later failure leaves the
            # transaction id claimed with no event behind it, and the shop
            # could never retry that order.
            if event_type in ("purchase", "refund") and transaction_id:
                try:
                    self.db.execute(
                        text(
                            "INSERT INTO ecommerce_transactions "
                            "  (website_id, event_type, transaction_id) "
                            "VALUES (:w, :t, :tx)"
                        ),
                        {"w": website.id, "t": event_type, "tx": transaction_id},
                    )
                except IntegrityError as e:
                    # Caught here rather than around the commit below: this
                    # statement raises where it runs, not at commit, so the
                    # handler further down never saw it and a retried purchase
                    # was answered with an error instead of being ignored.
                    self.db.rollback()
                    pgcode = getattr(getattr(e, "orig", None), "pgcode", None)
                    if pgcode == "23505":  # unique_violation
                        logger.info(
                            f"Duplicate purchase ignored: website_id={website.id}, "
                            f"transaction_id={transaction_id}"
                        )
                        return True, "Duplicate transaction ignored", None
                    logger.error(f"Could not claim transaction: {e}")
                    return False, "Invalid event data", None

            self.db.add(ecommerce_event)
            for line in lines:
                self.db.add(EcommerceItem(
                    website_id=website.id,
                    transaction_id=transaction_id,
                    product_id=_field(line, "product_id"),
                    product_name=_field(line, "product_name"),
                    product_category=_field(line, "product_category"),
                    product_brand=_field(line, "product_brand"),
                    product_variant=_field(line, "product_variant"),
                    quantity=int(_field(line, "quantity") or 1),
                    price=_field(line, "price"),
                    currency=currency.upper(),
                    visitor_hash=visitor_hash,
                    timestamp=ecommerce_event.timestamp,
                ))
            try:
                self.db.commit()
            except IntegrityError as e:
                self.db.rollback()
                # ONLY a unique-violation on the claim is a legitimate
                # duplicate; every other IntegrityError (check constraints,
                # FKs) is a real failure that must not be reported as success,
                # because that silently drops revenue.
                pgcode = getattr(getattr(e, "orig", None), "pgcode", None)
                if pgcode == "23505":  # unique_violation
                    logger.info(
                        f"Duplicate purchase ignored: website_id={website.id}, "
                        f"transaction_id={transaction_id}"
                    )
                    return True, "Duplicate transaction ignored", None
                logger.error(f"E-commerce event integrity error: {e}")
                return False, "Invalid event data", None

            # No refresh here. It would issue a SELECT, and the tracking
            # context may insert but never read, so under row-level security
            # this raised and the whole call reported failure after the row
            # had already been written. Nothing needs re-reading anyway: the
            # id comes from the sequence before the insert (see
            # implicit_returning on the model) and the session does not expire
            # attributes on commit.

            logger.info(
                f"E-commerce event recorded: website_id={website.id}, "
                f"type={event_type}, product={product_name}, revenue={revenue}"
            )
            return True, "E-commerce event recorded", ecommerce_event.id

        except Exception as e:
            self.db.rollback()
            logger.error(f"Error recording e-commerce event: {e}", exc_info=True)
            return False, "Failed to record e-commerce event", None

    def resolve_currency(self, website_id: int, currency: Optional[str] = None) -> str:
        """Pick which currency's revenue to report.

        Revenue figures can't be summed across currencies, so every query is
        scoped to one. Defaulting that to USD meant a shop selling in SEK/EUR
        saw a permanent zero; instead, fall back to the currency this site
        actually records the most transactions in.
        """
        if currency:
            return currency.upper()

        row = self.db.query(
            EcommerceEvent.currency,
            func.count(EcommerceEvent.id).label('n')
        ).filter(
            EcommerceEvent.website_id == website_id,
            EcommerceEvent.event_type == 'purchase',
        ).group_by(EcommerceEvent.currency).order_by(func.count(EcommerceEvent.id).desc()).first()

        return row.currency if row else "USD"

    def get_revenue_stats(
        self,
        website_id: int,
        start_date: datetime,
        end_date: datetime,
        currency: Optional[str] = None,
        filters: Optional[FilterSet] = None
    ) -> Dict:
        """
        Get revenue statistics for a date range.

        `filters` narrows this, as it does every report in this service, to
        the visitors with a matching pageview in the range
        (FilterSet.visitor_conditions).

        Args:
            website_id: Website ID
            start_date: Start date (inclusive)
            end_date: End date (inclusive)
            currency: Currency to report in; defaults to the site's most-used

        Returns:
            Dict: Revenue statistics
        """
        currency = self.resolve_currency(website_id, currency)
        logger.info(f"Getting revenue stats: website_id={website_id}, currency={currency}")

        try:
            # Purchases add to revenue and refunds take away from it, so the
            # figure is net. A refund is not an order, so everything else
            # counts purchases only.
            is_purchase = EcommerceEvent.event_type == 'purchase'
            stats = self.db.query(
                func.sum(case(
                    (is_purchase, EcommerceEvent.revenue),
                    else_=-EcommerceEvent.revenue,
                )).label('total_revenue'),
                func.sum(case((is_purchase, EcommerceEvent.revenue), else_=0)).label('gross_revenue'),
                func.count(distinct(case((is_purchase, EcommerceEvent.transaction_id)))).label('total_transactions'),
                func.sum(case((is_purchase, EcommerceEvent.tax), else_=0)).label('total_tax'),
                func.sum(case((is_purchase, EcommerceEvent.shipping), else_=0)).label('total_shipping'),
                func.count(distinct(case((is_purchase, EcommerceEvent.visitor_hash)))).label('unique_customers')
            ).filter(
                and_(
                    EcommerceEvent.website_id == website_id,
                    EcommerceEvent.event_type.in_(('purchase', 'refund')),
                    EcommerceEvent.timestamp >= start_date,
                    EcommerceEvent.timestamp <= end_date,
                    EcommerceEvent.currency == currency.upper(),
                    EcommerceEvent.revenue.isnot(None),
                    *visitor_conditions(
                        filters, EcommerceEvent.visitor_hash, website_id, start_date, end_date
                    ),
                )
            ).first()

            total_revenue = float(stats.total_revenue) if stats.total_revenue else 0.0
            total_transactions = stats.total_transactions or 0
            total_tax = float(stats.total_tax) if stats.total_tax else 0.0
            total_shipping = float(stats.total_shipping) if stats.total_shipping else 0.0
            unique_customers = stats.unique_customers or 0

            # Average order value is what an order was worth when placed, so it
            # uses the gross figure: a refund does not make an order smaller.
            gross_revenue = float(stats.gross_revenue) if stats.gross_revenue else 0.0
            average_order_value = gross_revenue / total_transactions if total_transactions > 0 else 0.0

            result = {
                "total_revenue": Decimal(str(total_revenue)),
                "total_transactions": total_transactions,
                "average_order_value": Decimal(str(average_order_value)),
                "total_tax": Decimal(str(total_tax)),
                "total_shipping": Decimal(str(total_shipping)),
                "unique_customers": unique_customers,
                "currency": currency.upper()
            }

            logger.debug(f"Revenue stats: {total_revenue} {currency}, {total_transactions} transactions")
            return result

        except Exception as e:
            logger.error(f"Error getting revenue stats: {e}", exc_info=True)
            return {
                "total_revenue": Decimal("0"),
                "total_transactions": 0,
                "average_order_value": Decimal("0"),
                "total_tax": Decimal("0"),
                "total_shipping": Decimal("0"),
                "unique_customers": 0,
                "currency": currency.upper()
            }

    def get_top_products(
        self,
        website_id: int,
        start_date: datetime,
        end_date: datetime,
        limit: int = 10,
        currency: Optional[str] = None,
        filters: Optional[FilterSet] = None
    ) -> Dict:
        """
        Get top selling products.

        Revenue is reported in one currency, chosen the same way as for the
        totals, so the list and the headline figure agree.

        Args:
            website_id: Website ID
            start_date: Start date (inclusive)
            end_date: End date (inclusive)
            limit: Maximum number of products to return
            currency: Currency to report in; defaults to the site's most-used

        Returns:
            Dict: Top products list
        """
        currency = self.resolve_currency(website_id, currency)
        logger.info(f"Getting top products: website_id={website_id}, currency={currency}")

        try:
            # Products from two places (#181): a purchase sent with one
            # product carries it on its own row, at the order's revenue, as
            # it always has; a purchase sent with items has a row per line in
            # ecommerce_items, at quantity times unit price, and none on the
            # purchase row. One union, so a product sold both ways is one row
            # and its buyers are counted once.
            from sqlalchemy import select, union_all

            single = select(
                EcommerceEvent.product_id.label("product_id"),
                EcommerceEvent.product_name.label("product_name"),
                EcommerceEvent.product_category.label("product_category"),
                EcommerceEvent.quantity.label("quantity"),
                EcommerceEvent.revenue.label("amount"),
                EcommerceEvent.visitor_hash.label("visitor_hash"),
            ).where(
                EcommerceEvent.website_id == website_id,
                EcommerceEvent.event_type == 'purchase',
                EcommerceEvent.timestamp >= start_date,
                EcommerceEvent.timestamp <= end_date,
                EcommerceEvent.currency == currency,
                EcommerceEvent.product_name.isnot(None),
                *visitor_conditions(
                    filters, EcommerceEvent.visitor_hash, website_id, start_date, end_date
                ),
            )
            lines = select(
                EcommerceItem.product_id,
                EcommerceItem.product_name,
                EcommerceItem.product_category,
                EcommerceItem.quantity,
                (EcommerceItem.price * EcommerceItem.quantity).label("amount"),
                EcommerceItem.visitor_hash,
            ).where(
                EcommerceItem.website_id == website_id,
                EcommerceItem.timestamp >= start_date,
                EcommerceItem.timestamp <= end_date,
                EcommerceItem.currency == currency,
                *visitor_conditions(
                    filters, EcommerceItem.visitor_hash, website_id, start_date, end_date
                ),
            )
            sold = union_all(single, lines).subquery()

            products = self.db.execute(
                select(
                    sold.c.product_id,
                    sold.c.product_name,
                    sold.c.product_category,
                    func.sum(sold.c.quantity).label('units_sold'),
                    func.sum(sold.c.amount).label('total_revenue'),
                    func.count(distinct(sold.c.visitor_hash)).label('unique_buyers'),
                ).group_by(
                    sold.c.product_id, sold.c.product_name, sold.c.product_category
                ).order_by(func.sum(sold.c.amount).desc()).limit(limit)
            ).all()

            total_products = self.db.execute(
                select(func.count(distinct(sold.c.product_id)))
            ).scalar() or 0

            product_list = [
                {
                    "product_id": p.product_id,
                    "product_name": p.product_name,
                    "product_category": p.product_category,
                    "units_sold": p.units_sold or 0,
                    "total_revenue": Decimal(str(p.total_revenue)) if p.total_revenue else Decimal("0"),
                    "unique_buyers": p.unique_buyers or 0
                }
                for p in products
            ]

            result = {
                "products": product_list,
                "total_products": total_products
            }

            logger.debug(f"Found {len(product_list)} top products")
            return result

        except Exception as e:
            logger.error(f"Error getting top products: {e}", exc_info=True)
            return {
                "products": [],
                "total_products": 0
            }

    def get_conversion_funnel(
        self,
        website_id: int,
        start_date: datetime,
        end_date: datetime,
        filters: Optional[FilterSet] = None
    ) -> Dict:
        """
        Get conversion funnel analysis.

        Analyzes the conversion funnel from product view to purchase:
        - view_item → add_to_cart → begin_checkout → purchase

        Args:
            website_id: Website ID
            start_date: Start date (inclusive)
            end_date: End date (inclusive)

        Returns:
            Dict: Conversion funnel statistics
        """
        logger.info(f"Getting conversion funnel: website_id={website_id}")

        try:
            base_conditions = [
                EcommerceEvent.website_id == website_id,
                EcommerceEvent.timestamp >= start_date,
                EcommerceEvent.timestamp <= end_date,
                *visitor_conditions(
                    filters, EcommerceEvent.visitor_hash, website_id, start_date, end_date
                ),
            ]

            # Count unique visitors for each funnel stage
            viewed_products = self.db.query(
                func.count(distinct(EcommerceEvent.visitor_hash))
            ).filter(
                and_(*base_conditions, EcommerceEvent.event_type == 'view_item')
            ).scalar() or 0

            added_to_cart = self.db.query(
                func.count(distinct(EcommerceEvent.visitor_hash))
            ).filter(
                and_(*base_conditions, EcommerceEvent.event_type == 'add_to_cart')
            ).scalar() or 0

            started_checkout = self.db.query(
                func.count(distinct(EcommerceEvent.visitor_hash))
            ).filter(
                and_(*base_conditions, EcommerceEvent.event_type == 'begin_checkout')
            ).scalar() or 0

            completed_purchase = self.db.query(
                func.count(distinct(EcommerceEvent.visitor_hash))
            ).filter(
                and_(*base_conditions, EcommerceEvent.event_type == 'purchase')
            ).scalar() or 0

            # Calculate conversion rates
            cart_rate = (added_to_cart / viewed_products * 100) if viewed_products > 0 else 0.0
            checkout_rate = (started_checkout / added_to_cart * 100) if added_to_cart > 0 else 0.0
            purchase_rate = (completed_purchase / started_checkout * 100) if started_checkout > 0 else 0.0
            overall_conversion = (completed_purchase / viewed_products * 100) if viewed_products > 0 else 0.0

            result = {
                "viewed_products": viewed_products,
                "added_to_cart": added_to_cart,
                "cart_rate": round(cart_rate, 2),
                "started_checkout": started_checkout,
                "checkout_rate": round(checkout_rate, 2),
                "completed_purchase": completed_purchase,
                "purchase_rate": round(purchase_rate, 2),
                "overall_conversion": round(overall_conversion, 2)
            }

            logger.debug(f"Conversion funnel: {overall_conversion}% overall conversion")
            return result

        except Exception as e:
            logger.error(f"Error getting conversion funnel: {e}", exc_info=True)
            return {
                "viewed_products": 0,
                "added_to_cart": 0,
                "cart_rate": 0.0,
                "started_checkout": 0,
                "checkout_rate": 0.0,
                "completed_purchase": 0,
                "purchase_rate": 0.0,
                "overall_conversion": 0.0
            }

    def get_revenue_timeseries(
        self,
        website_id: int,
        start_date: datetime,
        end_date: datetime,
        currency: Optional[str] = None,
        tz: str = DEFAULT_TIMEZONE,
        filters: Optional[FilterSet] = None
    ) -> Dict:
        """
        Get revenue over time (timeseries data), one row per day in `tz`,
        the website's time zone.

        Args:
            website_id: Website ID
            start_date: Start date (inclusive)
            end_date: End date (inclusive)
            currency: Filter by currency code

        Returns:
            Dict: Revenue timeseries data
        """
        currency = self.resolve_currency(website_id, currency)
        logger.info(f"Getting revenue timeseries: website_id={website_id}, currency={currency}")

        try:
            # Group by day, net of refunds (see get_revenue_stats)
            is_purchase = EcommerceEvent.event_type == 'purchase'
            day_of = sql_local_day(EcommerceEvent.timestamp, tz)
            results = self.db.query(
                day_of.label('date'),
                func.sum(case(
                    (is_purchase, EcommerceEvent.revenue),
                    else_=-EcommerceEvent.revenue,
                )).label('revenue'),
                func.count(distinct(case((is_purchase, EcommerceEvent.transaction_id)))).label('transactions')
            ).filter(
                and_(
                    EcommerceEvent.website_id == website_id,
                    EcommerceEvent.event_type.in_(('purchase', 'refund')),
                    EcommerceEvent.timestamp >= start_date,
                    EcommerceEvent.timestamp <= end_date,
                    EcommerceEvent.currency == currency.upper(),
                    EcommerceEvent.revenue.isnot(None),
                    *visitor_conditions(
                        filters, EcommerceEvent.visitor_hash, website_id, start_date, end_date
                    ),
                )
            ).group_by(day_of).order_by(day_of).all()

            data = []
            total_revenue = Decimal("0")
            total_transactions = 0

            for row in results:
                revenue = Decimal(str(row.revenue)) if row.revenue else Decimal("0")
                transactions = row.transactions or 0
                avg_order_value = revenue / transactions if transactions > 0 else Decimal("0")

                data.append({
                    "date": row.date.isoformat(),
                    # float, not Decimal: this feeds `| tojson` straight into a
                    # <script> block for Chart.js, and Python's json encoder
                    # (which Jinja's tojson uses) doesn't know Decimal — every
                    # visit to the revenue page 500'd once real money data
                    # existed to serialize.
                    "revenue": float(revenue),
                    "transactions": transactions,
                    "average_order_value": float(avg_order_value)
                })

                total_revenue += revenue
                total_transactions += transactions

            result = {
                "data": data,
                "total_revenue": float(total_revenue),
                "total_transactions": total_transactions
            }

            logger.debug(f"Revenue timeseries: {len(data)} data points")
            return result

        except Exception as e:
            logger.error(f"Error getting revenue timeseries: {e}", exc_info=True)
            return {
                "data": [],
                "total_revenue": Decimal("0"),
                "total_transactions": 0
            }
