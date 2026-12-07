from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://localhost:8000/auth/callback"

    session_secret: str = "change-me"
    # comma-separated Google accounts allowed to sign in; empty = anyone (local dev only)
    allowed_emails: str = ""
    secure_cookies: bool = False  # True in production (HTTPS only)
    token_encryption_key: str = ""

    database_url: str = "sqlite:///./grader.db"
    storage_dir: Path = Path("./storage")
    default_course_id: str = "871022945550"

    claude_model: str = "claude-opus-5-5"
    ocr_min_confidence: float = 0.80
    # a total within this many marks of a grade boundary is flagged for review
    boundary_margin: float = 0.5
    grade_boundaries: list[float] = []

    classroom_profile_dir: Path = Path("./classroom_profile")
    publish_output_dir: Path = Path("./publish_output")


@lru_cache
def get_settings() -> Settings:
    return Settings()
