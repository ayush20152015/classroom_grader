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
PREFIXES = {"connector": "cg_", "helper": "cgh_"}  # helper = the publisher helper on a teacher's computer


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _of_kind(db: Session, user: User, kind: str):
    q = db.query(ConnectorKey).filter_by(user_id=user.id)
    # rows made before keys had a kind are connector keys
    return q.filter((ConnectorKey.kind == kind) | (ConnectorKey.kind.is_(None))) if kind == "connector" \
        else q.filter(ConnectorKey.kind == kind)


def create(db: Session, user: User, kind: str = "connector") -> str:
    """A new secret of this kind for this teacher; the previous one stops working."""
    _of_kind(db, user, kind).delete(synchronize_session=False)
    token = PREFIXES[kind] + secrets.token_urlsafe(32)
    db.add(ConnectorKey(user_id=user.id, token_hash=_hash(token), kind=kind))
    db.commit()
    return token


def revoke(db: Session, user: User, kind: str = "connector") -> None:
    _of_kind(db, user, kind).delete(synchronize_session=False)
    db.commit()


def last_seen(db: Session, user: User, kind: str):
    k = _of_kind(db, user, kind).one_or_none()
    return None if k is None else _aware(k.last_used_at)


def _aware(t):
    return t.replace(tzinfo=timezone.utc) if t is not None and t.tzinfo is None else t


def status(db: Session, user: User, kind: str = "connector") -> dict:
    k = _of_kind(db, user, kind).one_or_none()
    if k is None:
        return {"connected": False}
    return {"connected": True, "created_at": k.created_at.isoformat(),
            "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None}


def user_for(db: Session, token: str, kind: str = "connector", touch_every: int = 60) -> User | None:
    if not token.startswith(PREFIXES[kind]):
        return None
    k = db.query(ConnectorKey).filter_by(token_hash=_hash(token)).one_or_none()
    if k is None or (k.kind or "connector") != kind:
        return None
    now = datetime.now(timezone.utc)
    last = _aware(k.last_used_at)
    if last is None or (now - last).total_seconds() > touch_every:  # don't write on every call
        k.last_used_at = now
        db.commit()
    return db.get(User, k.user_id)
