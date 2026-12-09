from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from google.auth.exceptions import RefreshError
from googleapiclient.discovery import build
from sqlalchemy.orm import Session

from app.auth.google import decrypt_credentials, encrypt_credentials, fresh, make_flow
from app.config import get_settings
from app.db import get_db
from app.models import User

router = APIRouter(prefix="/auth", tags=["auth"])


def redirect_uri(request: Request) -> str:
    """GOOGLE_REDIRECT_URI if set, else the callback on whatever address the app
    was opened at (localhost, or a Cloudflare tunnel URL that changes per run)."""
    return get_settings().google_redirect_uri or str(request.url_for("callback"))


@router.get("/login")
def login(request: Request):
    flow = make_flow(redirect_uri(request))
    url, state = flow.authorization_url(
        access_type="offline", prompt="consent", include_granted_scopes="true"
    )
    request.session["oauth_state"] = state
    request.session["code_verifier"] = flow.code_verifier
    return RedirectResponse(url)


@router.get("/callback")
def callback(request: Request, db: Session = Depends(get_db)):
    state = request.session.pop("oauth_state", None)
    if not state or request.query_params.get("state") != state:
        raise HTTPException(400, "OAuth state mismatch")
    if "error" in request.query_params:
        raise HTTPException(401, f"Google sign-in failed: {request.query_params['error']}")

    flow = make_flow(redirect_uri(request), state)
    flow.code_verifier = request.session.pop("code_verifier", None)
    flow.fetch_token(authorization_response=str(request.url))
    creds = flow.credentials

    email = build("oauth2", "v2", credentials=creds).userinfo().get().execute()["email"]
    if not email_allowed(email):
        raise HTTPException(403, f"{email} is not allowed to use this app")
    user = db.query(User).filter_by(email=email).one_or_none()
    if user is None:
        user = User(email=email, encrypted_token="")
        db.add(user)
    user.encrypted_token = encrypt_credentials(creds)
    db.commit()

    request.session["user_id"] = user.id
    return RedirectResponse("/")


def email_allowed(email: str) -> bool:
    allowed = {e.strip().lower() for e in get_settings().allowed_emails.split(",") if e.strip()}
    return not allowed or email.lower() in allowed


@router.get("/me")
def me(request: Request, db: Session = Depends(get_db)):
    uid = request.session.get("user_id")
    user = db.get(User, uid) if uid else None
    if user is None:
        raise HTTPException(401, "Not signed in")
    return {"email": user.email, "grading_mode": get_settings().llm_provider}


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return {"ok": True}


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = request.session.get("user_id")
    user = db.get(User, uid) if uid else None
    if user is None:
        raise HTTPException(401, "Not signed in: visit /auth/login")
    return user


def google_credentials(user: User = Depends(current_user), db: Session = Depends(get_db)):
    try:
        creds = fresh(decrypt_credentials(user.encrypted_token))
    except RefreshError:
        raise HTTPException(401, "Google access expired or revoked: visit /auth/login")
    user.encrypted_token = encrypt_credentials(creds)
    db.commit()
    return creds
