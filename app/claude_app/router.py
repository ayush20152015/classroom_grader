"""Web app endpoints for setting up the Claude connector."""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.auth.router import current_user
from app.claude_app import keys
from app.config import get_settings
from app.db import get_db
from app.models import User

router = APIRouter(prefix="/connector", tags=["claude app"])


def base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


@router.get("")
def connector_status(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return keys.status(db, user) | {"grading_mode": get_settings().llm_provider}


@router.post("")
def create_link(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """A new connector link (shown once). Replaces any earlier link."""
    token = keys.create(db, user)
    return {"url": f"{base_url(request)}/mcp/{token}", "name": "Classroom Grader"}


@router.delete("")
def revoke_link(db: Session = Depends(get_db), user: User = Depends(current_user)):
    keys.revoke(db, user)
    return {"ok": True}
