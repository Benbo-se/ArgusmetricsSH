"""One page load's Core Web Vitals (#228). No visitor identifier at all."""
from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Index, Integer, Numeric, String
from sqlalchemy.sql import func

from app.database import Base


class WebVital(Base):
    __tablename__ = "web_vitals"

    id = Column(BigInteger, primary_key=True)
    website_id = Column(Integer, ForeignKey("websites.id", ondelete="CASCADE"), nullable=False)
    path = Column(String(2048), nullable=False)
    device_type = Column(String(16), nullable=True)
    lcp_ms = Column(Integer, nullable=True)
    inp_ms = Column(Integer, nullable=True)
    ttfb_ms = Column(Integer, nullable=True)
    cls = Column(Numeric(8, 4), nullable=True)
    timestamp = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("idx_web_vitals_website_timestamp", "website_id", "timestamp"),
    )
