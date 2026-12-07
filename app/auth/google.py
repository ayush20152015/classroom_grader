"""Service III: Google OAuth + encrypted token storage."""

import json

from cryptography.fernet import Fernet
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow

from app.config import get_settings

SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/classroom.courses.readonly",
    "https://www.googleapis.com/auth/classroom.coursework.students",
    "https://www.googleapis.com/auth/classroom.rosters.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
]


def make_flow(redirect_uri: str, state: str | None = None) -> Flow:
    s = get_settings()
    config = {
        "web": {
            "client_id": s.google_client_id,
            "client_secret": s.google_client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [redirect_uri],
        }
    }
    flow = Flow.from_client_config(config, scopes=SCOPES, state=state)
    flow.redirect_uri = redirect_uri
    return flow


def _fernet() -> Fernet:
    key = get_settings().token_encryption_key
    if not key:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY is not set (see .env.example)")
    return Fernet(key.encode())


def encrypt_credentials(creds: Credentials) -> str:
    return _fernet().encrypt(creds.to_json().encode()).decode()


def decrypt_credentials(blob: str) -> Credentials:
    info = json.loads(_fernet().decrypt(blob.encode()))
    return Credentials.from_authorized_user_info(info, SCOPES)


def fresh(creds: Credentials) -> Credentials:
    """Refresh an expired access token using the stored refresh token."""
    if not creds.valid and creds.refresh_token:
        creds.refresh(Request())
    return creds
