"""A rule that keeps some traffic out of one website's statistics (#221)."""
from sqlalchemy import (
    BigInteger, CheckConstraint, Column, DateTime, ForeignKey, Integer, String,
    UniqueConstraint, text,
)
from sqlalchemy.sql import func

from app.database import Base

#: What a rule can look at. The order is the order the form offers them in.
KINDS = ("ip", "country", "path", "referrer", "hostname")


class BlockRule(Base):
    """
    Attributes:
        id: Primary key
        website_id: The website the rule belongs to
        kind: One of KINDS
        value: What the rule matches, already normalised: an address or a
            range, a two-letter country code, a page pattern, a host
        hits: How many requests the rule has turned away
        last_hit_at: When the last of them was
        created_at: When the rule was made. A rule only acts from then on.
    """

    __tablename__ = "block_rules"

    id = Column(Integer, primary_key=True)
    website_id = Column(Integer, ForeignKey("websites.id", ondelete="CASCADE"), nullable=False)
    kind = Column(String(16), nullable=False)
    value = Column(String(500), nullable=False)
    hits = Column(BigInteger, nullable=False, default=0, server_default=text("0"))
    last_hit_at = Column(DateTime(timezone=True), nullable=True)
    # Earlier pageviews this rule labelled when it was made (#221), and so
    # left out of the statistics until it is deleted.
    history_labelled = Column(BigInteger, nullable=False, default=0, server_default=text("0"))
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("website_id", "kind", "value", name="uq_block_rules_rule"),
        CheckConstraint(
            "kind IN ('ip', 'country', 'path', 'referrer', 'hostname')",
            name="block_rules_kind",
        ),
    )

    def __repr__(self) -> str:
        return f"<BlockRule(id={self.id}, website_id={self.website_id}, kind={self.kind})>"
