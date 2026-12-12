"""
Alert Settings model for configuring traffic spike alerts.

Allows users to configure when they should receive alerts about unusual traffic.
"""
from sqlalchemy import Column, DateTime, Integer, Float, Boolean, ForeignKey, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import func
from app.database import Base


class AlertSettings(Base):
    """
    Alert Settings model for traffic spike alerts configuration.

    Attributes:
        id: Primary key
        website_id: Foreign key to website (one-to-one relationship)
        spike_threshold: Multiplier for spike detection (e.g., 2.0 = 200% of typical)
        email_enabled: Whether to send email alerts
        alert_email: Email address to send alerts to
    """

    __tablename__ = "alert_settings"

    id = Column(Integer, primary_key=True)
    website_id = Column(Integer, ForeignKey("websites.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    spike_threshold = Column(Float, nullable=False, default=2.0)  # 200% of typical
    email_enabled = Column(Boolean, nullable=False, default=True)
    alert_email = Column(String(255), nullable=False)
    # When the last alert went out; the check stays quiet for a cooldown after.
    last_alerted_at = Column(DateTime(timezone=True), nullable=True)
    # Whether an hour with no pageviews, where there are always some, is
    # reported (#217). Its cooldown is its own.
    drop_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    last_drop_alerted_at = Column(DateTime(timezone=True), nullable=True)
    # Whether a goal that converts every day and has gone a whole day
    # without is reported (#217). Each goal keeps its own cooldown.
    goal_quiet_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    # The other anomalies (#217): a rare country carrying the hour, a visitor
    # loading fifty pages an hour, referrer spam. Off until asked for. When
    # each kind last went out, as {kind: iso time}.
    anomaly_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    anomaly_alerted_at = Column(JSONB, nullable=True)
    # Where alerts are also posted as JSON, when the owner gave an address.
    webhook_url = Column(String(500), nullable=True)

    def __repr__(self) -> str:
        return f"<AlertSettings(website_id={self.website_id}, threshold={self.spike_threshold}x)>"
