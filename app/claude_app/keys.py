"""Connector links: one secret per teacher, stored only as a hash.

The link is https://<app>/mcp/<secret>. Anyone holding it can act as that
teacher through the connector, so it is shown once, can be replaced at any time
(which cuts off the old one), and the teacher's Google sign-in rules still apply.
"""

import hashlib
import secrets
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models import ConnectorKey, User

PREFIX = "cg_"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create(db: Session, user: User) -> str:
    """A new secret for this teacher; any previous one stops working."""
    db.query(ConnectorKey).filter_by(user_id=user.id).delete()
    token = PREFIX + secrets.token_urlsafe(32)
    db.add(ConnectorKey(user_id=user.id, token_hash=_hash(token)))
    db.commit()
    return token


def revoke(db: Session, user: User) -> None:
    db.query(ConnectorKey).filter_by(user_id=user.id).delete()
    db.commit()


def status(db: Session, user: User) -> dict:
    k = db.query(ConnectorKey).filter_by(user_id=user.id).one_or_none()
    if k is None:
        return {"connected": False}
    return {"connected": True, "created_at": k.created_at.isoformat(),
            "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None}


def user_for(db: Session, token: str) -> User | None:
    if not token.startswith(PREFIX):
        return None
    k = db.query(ConnectorKey).filter_by(token_hash=_hash(token)).one_or_none()
    if k is None:
        return None
    now = datetime.now(timezone.utc)
    last = k.last_used_at.replace(tzinfo=timezone.utc) if k.last_used_at and k.last_used_at.tzinfo is None else k.last_used_at
    if last is None or (now - last).total_seconds() > 60:  # don't write on every call
        k.last_used_at = now
        db.commit()
    return db.get(User, k.user_id)
