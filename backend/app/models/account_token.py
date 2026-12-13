"""A read token that belongs to a person rather than to one website (#212).

It acts as that person on every website they can read, with their roles, and
on nothing else. Only the SHA-256 of the token is stored, as for a website's.
"""
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.sql import func

from app.database import Base


class AccountToken(Base):
    __tablename__ = "account_tokens"

    id = Column(Integer, primary_key=True)
    user_email = Column(
        String(255), ForeignKey("users.email", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False, index=True,
    )
    name = Column(String(255), nullable=False)
    token = Column(String(128), nullable=False, unique=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<AccountToken(id={self.id})>"
