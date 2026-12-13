"""Account tokens (#212): a read token for every website a person can read.

A website's read token answers for that website only, which is right for a
script on one site and wrong for an agency with twelve clients, or a
dashboard in Grafana that shows them side by side. An account token acts as
the person who made it, with their roles, so it reads what they could read
signed in and nothing more, and it stops when their access to a site does.

It can only read: the endpoints that take a token are all GETs. It can
expire. The raw token is shown once; only its SHA-256 is stored.
"""
import secrets
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.account_token import AccountToken
from app.services.token_service import TokenService

#: Enough for every tool a person uses, few enough to keep the list readable.
MAX_PER_ACCOUNT = 20
EXPIRY_CHOICES = (None, 30, 90, 365)
#: A raw account token starts with this, so a leaked one is recognisable in
#: a log or a scanner, and so the two kinds are never confused when pasted.
PREFIX = "argacc_"


class AccountTokenError(ValueError):
    """A reason, in a sentence for the person, not to make the token."""


def create(db: Session, user_email: str, name: str,
           expires_in_days: Optional[int] = None) -> Tuple[AccountToken, str]:
    name = (name or "").strip()
    if not name or len(name) > 255:
        raise AccountTokenError("Give the token a name of up to 255 characters.")
    if expires_in_days not in EXPIRY_CHOICES:
        raise AccountTokenError("Choose when the token stops working.")
    if db.query(AccountToken).filter(AccountToken.user_email == user_email).count() >= MAX_PER_ACCOUNT:
        raise AccountTokenError(f"An account can hold {MAX_PER_ACCOUNT} tokens. Revoke one to make another.")
    raw = PREFIX + secrets.token_urlsafe(48)
    token = AccountToken(
        user_email=user_email,
        name=name,
        token=TokenService.hash_token(raw),
        expires_at=(datetime.now(timezone.utc) + timedelta(days=expires_in_days)
                    if expires_in_days else None),
    )
    db.add(token)
    db.commit()
    db.refresh(token)
    return token, raw


def listed(db: Session, user_email: str) -> List[AccountToken]:
    return (db.query(AccountToken)
            .filter(AccountToken.user_email == user_email)
            .order_by(AccountToken.created_at.desc(), AccountToken.id.desc())
            .all())


def revoke(db: Session, user_email: str, token_id: int) -> bool:
    deleted = (db.query(AccountToken)
               .filter(AccountToken.id == token_id, AccountToken.user_email == user_email)
               .delete(synchronize_session=False))
    db.commit()
    return bool(deleted)


def resolve(db: Session, token_hash: str) -> Optional[str]:
    """Whose token this is, or None. Runs before any context exists."""
    return db.execute(text("SELECT argus_resolve_account_token(:h)"), {"h": token_hash}).scalar()


def touch(db: Session, token_hash: str) -> None:
    """Record the use, in the context of the person it acts as."""
    db.query(AccountToken).filter(AccountToken.token == token_hash).update(
        {AccountToken.last_used_at: datetime.now(timezone.utc)}, synchronize_session=False
    )
    db.commit()
