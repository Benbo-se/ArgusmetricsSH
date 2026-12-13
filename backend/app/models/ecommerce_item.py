"""One line of a purchase (#181).

The purchase row in ecommerce_events holds the order: its total, tax,
shipping and transaction id, and every revenue figure sums those. A purchase
sent with items also has a row here per line, and Top Products sums these,
at quantity times unit price.
"""
from sqlalchemy import (DECIMAL, BigInteger, CheckConstraint, Column, DateTime, ForeignKey,
                        Index, Integer, String)
from sqlalchemy.sql import func

from app.database import Base


class EcommerceItem(Base):
    __tablename__ = "ecommerce_items"

    id = Column(BigInteger, primary_key=True)
    website_id = Column(Integer, ForeignKey("websites.id", ondelete="CASCADE"), nullable=False)
    transaction_id = Column(String(255), nullable=False)
    product_id = Column(String(255), nullable=True)
    product_name = Column(String(500), nullable=False)
    product_category = Column(String(255), nullable=True)
    product_brand = Column(String(255), nullable=True)
    product_variant = Column(String(255), nullable=True)
    quantity = Column(Integer, nullable=False, default=1, server_default="1")
    price = Column(DECIMAL(15, 2), nullable=False)
    currency = Column(String(3), nullable=False)
    visitor_hash = Column(String(64), nullable=False)
    timestamp = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("idx_ecommerce_items_website_timestamp", "website_id", "timestamp"),
        CheckConstraint("quantity > 0", name="ecommerce_items_quantity_positive"),
        CheckConstraint("price >= 0", name="ecommerce_items_price_positive"),
        # The tracking context may insert and never read, so the id comes
        # from the sequence before the insert rather than from RETURNING.
        {"implicit_returning": False},
    )
