"""
Goal model for tracking custom conversion events.

Goals allow users to track specific events like signups, purchases, downloads, etc.
"""
from sqlalchemy import BigInteger, CheckConstraint, Column, Date, Integer, String, DateTime, ForeignKey, Index, Numeric
from sqlalchemy.sql import func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship
from app.database import Base


class Goal(Base):
    """
    Goal model for defining trackable conversion events.

    Attributes:
        id: Primary key
        website_id: Foreign key to website
        name: Human-readable goal name (e.g., "Newsletter Signup")
        event_name: Event identifier used in tracking (e.g., "newsletter_signup"),
            for a goal that counts an event
        path_pattern: The page that counts (e.g., "/thanks", "/order/*/done"),
            for a goal that counts a pageview. A goal has one or the other.
        created_at: When the goal was created
    """

    __tablename__ = "goals"

    id = Column(Integer, primary_key=True)
    website_id = Column(Integer, ForeignKey("websites.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    event_name = Column(String(255), nullable=True)
    path_pattern = Column(String(500), nullable=True)
    # For a goal on an event: the properties the event must carry, as an
    # object of strings ({"plan": "pro"}). NULL converts on any event of
    # the name. See goals_service.event_matches.
    event_properties = Column(JSONB, nullable=True)
    # What one conversion is worth to the owner, for a site with no orders to
    # measure it by. Both or neither (goals_value_with_currency).
    value = Column(Numeric(12, 2), nullable=True)
    currency = Column(String(3), nullable=True)
    # Conversions in one day, in the website's time zone, that the owner
    # wants to hear about (#217). NULL for none. The alert goes once a day,
    # and target_alerted_on is the local date it last went.
    daily_target = Column(Integer, nullable=True)
    target_alerted_on = Column(Date, nullable=True)
    # When this goal was last reported as having stopped converting.
    quiet_alerted_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    # Relationships
    conversions = relationship("GoalConversion", back_populates="goal", cascade="all, delete-orphan")

    # Composite index for quick lookups
    __table_args__ = (
        Index('idx_goals_website_event', 'website_id', 'event_name'),
        CheckConstraint(
            '(event_name IS NOT NULL) <> (path_pattern IS NOT NULL)',
            name='goals_event_or_path',
        ),
        CheckConstraint(
            '(value IS NULL) = (currency IS NULL) AND (value IS NULL OR value > 0)',
            name='goals_value_with_currency',
        ),
        CheckConstraint(
            'daily_target IS NULL OR daily_target > 0',
            name='goals_daily_target_positive',
        ),
    )

    def __repr__(self) -> str:
        return f"<Goal(id={self.id}, name='{self.name}', event_name='{self.event_name}')>"


class GoalConversion(Base):
    """
    GoalConversion model for storing conversion events.

    Attributes:
        id: Primary key
        goal_id: Foreign key to goal
        website_id: Foreign key to website
        visitor_hash: Hashed visitor identifier
        timestamp: When the conversion happened
    """

    __tablename__ = "goal_conversions"

    id = Column(BigInteger, primary_key=True)
    goal_id = Column(Integer, ForeignKey("goals.id", ondelete="CASCADE"), nullable=False, index=True)
    website_id = Column(Integer, ForeignKey("websites.id", ondelete="CASCADE"), nullable=False, index=True)

    # Denormalised from websites.user_email so row-level security policies can
    # filter on an indexed column instead of joining through websites on every
    # row. Maintained by a database trigger, not by application code: this is a
    # security-relevant value, and a trigger cannot be forgotten by a new code
    # path or a manual fix over psql. Do not set it by hand.
    owner_email = Column(String(255), nullable=True, index=True)
    visitor_hash = Column(String(64), nullable=False)
    timestamp = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)

    # Relationships
    goal = relationship("Goal", back_populates="conversions")

    # Composite indexes for common query patterns
    __table_args__ = (
        Index('idx_goal_conversions_website_timestamp', 'website_id', 'timestamp'),
        Index('idx_goal_conversions_goal_timestamp', 'goal_id', 'timestamp'),
        # Unique-converter counts
        Index('idx_goal_conversions_website_visitor', 'website_id', 'visitor_hash'),
        # Written by the tracking endpoints, which row-level security keeps
        # write-only. INSERT ... RETURNING needs the new row to be readable,
        # so take the id from the sequence beforehand instead.
        {"implicit_returning": False},
    )

    def __repr__(self) -> str:
        return f"<GoalConversion(goal_id={self.goal_id}, visitor_hash='{self.visitor_hash[:8]}...', timestamp={self.timestamp})>"
