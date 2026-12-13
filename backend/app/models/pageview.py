"""
Pageview model for storing analytics time-series data.

Scaling note: When pageview volume exceeds ~50M rows/year, consider
PostgreSQL native table partitioning (PARTITION BY RANGE on timestamp),
or TimescaleDB hypertables (the bundled image ships the extension).
"""
from sqlalchemy import BigInteger, Boolean, Column, Integer, String, DateTime, ForeignKey, Index, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import func
from app.database import Base


class Pageview(Base):
    """
    Pageview model for storing analytics events as time-series data.

    Stores analytics pageview events as time-series data in PostgreSQL.

    Attributes:
        id: Primary key
        website_id: Foreign key to website
        path: Page path/URL visited
        referrer: Referrer URL (where visitor came from)
        country: Visitor's country code (e.g., 'SE', 'NO', 'DK')
        device_type: Device type (e.g., 'desktop', 'mobile', 'tablet')
        browser: Browser name (e.g., 'Chrome', 'Firefox', 'Safari')
        visitor_hash: Hashed visitor identifier for unique visitor tracking
        timestamp: Timestamp of the pageview
        utm_source: UTM source parameter (e.g., 'google', 'newsletter')
        utm_medium: UTM medium parameter (e.g., 'cpc', 'email')
        utm_campaign: UTM campaign parameter (e.g., 'summer_sale')
        utm_content: UTM content parameter (e.g., 'banner_ad')
        utm_term: UTM term parameter (e.g., 'running_shoes')
        os: Operating system family (e.g., 'Windows', 'macOS', 'Linux')
        os_version: Major version of the operating system (e.g., '10')
        browser_version: Major version of the browser (e.g., '126')
        language: Preferred language as language and region (e.g., 'sv-SE')
        hostname: Hostname the page was served from (e.g., 'blog.example.com')
        screen_width: Screen width in pixels
        screen_height: Screen height in pixels
        scroll_depth: Maximum scroll depth percentage (0-100)
        properties: Custom key-value properties (JSONB) for segmentation
        traffic_class: NULL for ordinary traffic, 'datacenter' when the
            address belonged to a hosting provider at the time of the visit
        engaged: True when the tracker reported that someone touched the
            page; NULL when no report came
    """

    __tablename__ = "pageviews"


    # Insert-heavy table: every index is a write tax, so single-column indexes
    # that are prefix-covered by the composites below (website_id, visitor_hash,
    # timestamp) or too low-cardinality to ever win (country, device, browser)
    # are deliberately absent.
    id = Column(BigInteger, primary_key=True)
    website_id = Column(Integer, ForeignKey("websites.id", ondelete="CASCADE"), nullable=False)

    # Denormalised from websites.user_email so row-level security policies can
    # filter on an indexed column instead of joining through websites on every
    # row. Maintained by a database trigger, not by application code: this is a
    # security-relevant value, and a trigger cannot be forgotten by a new code
    # path or a manual fix over psql. Do not set it by hand.
    owner_email = Column(String(255), nullable=True, index=True)
    path = Column(String(2048), nullable=False)
    referrer = Column(String(2048), nullable=True)
    country = Column(String(2), nullable=True)
    device_type = Column(String(50), nullable=True)
    browser = Column(String(100), nullable=True)
    visitor_hash = Column(String(64), nullable=False)
    timestamp = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    # UTM parameters for campaign tracking
    utm_source = Column(String(255), nullable=True)
    utm_medium = Column(String(255), nullable=True)
    utm_campaign = Column(String(255), nullable=True)
    utm_content = Column(String(255), nullable=True)
    utm_term = Column(String(255), nullable=True)

    # Screen size tracking (Sprint 2)
    screen_width = Column(Integer, nullable=True)
    screen_height = Column(Integer, nullable=True)

    # Scroll depth tracking (Sprint 2) - max scroll percentage reached
    scroll_depth = Column(Integer, nullable=True)  # 0-100

    # Visitor dimensions (#204). Deliberately coarse: major versions only, a
    # fixed list of operating systems, one language tag without script or
    # variant. The user agent and Accept-Language header they come from are
    # never stored. NULL on every row older than the columns, and wherever a
    # value could not be told; reports call that "Unknown". No indexes, for
    # the reason given above.
    os = Column(String(50), nullable=True)
    os_version = Column(String(20), nullable=True)
    browser_version = Column(String(20), nullable=True)
    language = Column(String(10), nullable=True)
    hostname = Column(String(253), nullable=True)

    # Custom properties (Session 6) - for advanced filtering/segmentation
    properties = Column(JSONB, nullable=True)

    # What kind of traffic this is, decided once at collection (#103). NULL is
    # an ordinary visit, which is every row older than the column and nearly
    # every row after it. 'datacenter' means the address belonged to a hosting
    # provider on the list in app/hosting_asns.py. The answer is all that is
    # kept: not the address, not the network, not the provider. Reports leave
    # labelled rows out unless the website has turned that off (counted, in
    # app/services/filters.py). No index: no query selects on it alone, it
    # only narrows a scan already bounded by website and time.
    traffic_class = Column(String(16), nullable=True)

    # Whether anyone did anything here (#298). The tracker reports it once,
    # at the first key, pointer, touch or scroll on a visible page, and that
    # is all it reports: one bit, with nothing about what was done. NULL means
    # no report came, which is an automated visit, a tab opened and never
    # looked at, and every row older than the column. Never false: nothing
    # ever reports that a person was absent.
    engaged = Column(Boolean, nullable=True)

    # Where the row was imported from, 'matomo' (#53). NULL for what the
    # tracker or a server recorded. An import is redone a day at a time by
    # replacing that day's imported rows, and undone by deleting them.
    imported_from = Column(String(16), nullable=True)

    # Composite indexes for common query patterns
    __table_args__ = (
        Index('idx_pageviews_website_timestamp', 'website_id', 'timestamp'),
        Index('idx_pageviews_website_visitor', 'website_id', 'visitor_hash'),
        # "Top pages over a date range" is the most common dashboard query
        Index('idx_pageviews_website_path_time', 'website_id', 'path', 'timestamp'),
        Index('idx_pageviews_properties', 'properties', postgresql_using='gin'),
        # Finding the pageview a scroll depth belongs to, newest first. The
        # visitor leaves every page, so this lookup runs about as often as a
        # pageview is recorded, and without it that is a scan of the website's
        # chunks to find one row.
        Index(
            'ix_pageviews_complete_lookup',
            'website_id', 'visitor_hash', 'path', text('"timestamp" DESC'),
        ),
        # Row-level security makes the tracking context write-only, and
        # INSERT ... RETURNING needs the new row to be readable to return it.
        # SQLAlchemy uses RETURNING by default to fetch the primary key, so
        # this makes it read the id from the sequence before inserting instead,
        # letting a write-only context still write.
        {"implicit_returning": False},
    )

    def __repr__(self) -> str:
        return f"<Pageview(website_id={self.website_id}, path='{self.path}', timestamp={self.timestamp})>"
