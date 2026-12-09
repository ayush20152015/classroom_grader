from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    google_client_id: str = ""
    google_client_secret: str = ""
    # empty = derive from the address the app is opened at
    google_redirect_uri: str = ""

    session_secret: str = "change-me"
    # comma-separated Google accounts allowed to sign in; empty = anyone (local dev only)
    allowed_emails: str = ""
    secure_cookies: bool = False  # True in production (HTTPS only)
    token_encryption_key: str = ""

    database_url: str = "sqlite:///./grader.db"
    storage_dir: Path = Path("./storage")
    # local = files on this machine's disk; supabase = shared bucket (needed for >1 server)
    storage_backend: str = "local"
    supabase_url: str = ""
    supabase_service_key: str = ""
    supabase_bucket: str = "grader-files"
    # background worker threads in each web process (0 = run `python -m app.worker` separately)
    worker_threads: int = 2
    default_course_id: str = "871022945550"

    # gemini     = free tier (Google may use free-tier content to improve its products)
    # claude     = Claude API, paid per submission, not used for training by default
    # claude_app = the teacher grades with Claude in the Claude desktop app, through
    #              this app's connector (no AI key on the server; see /connector)
    llm_provider: str = "gemini"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.8-flash"
    # models to fall back to when one's daily free quota is used up (each has its own):
    # "auto" = gemini_model, other Flash models, then Gemma; or a comma-separated list
    gemini_models: str = "auto"
    claude_model: str = "claude-opus-5-5"
    # a total within this many marks of a grade boundary is flagged for review
    boundary_margin: float = 0.5
    grade_boundaries: list[float] = []

    classroom_profile_dir: Path = Path("./classroom_profile")
    publish_output_dir: Path = Path("./publish_output")


@lru_cache
def get_settings() -> Settings:
    return Settings()
