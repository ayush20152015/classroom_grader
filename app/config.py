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
    # shown on the privacy policy and terms pages as the address for questions and
    # deletion requests; Google's app verification needs one
    contact_email: str = ""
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

    # ---- representative grading (docs/grading-architecture-plan.md) ----
    # off    = today's path: every submission graded on its own (default)
    # shadow = also embed, cluster and verify, and record what *would* have been reused,
    #          without changing any grade
    # on     = grade each cluster's representative in full, verify every member, reuse
    #          the representative's marks only for members verified equivalent
    representative_grading: str = "off"
    # embedding model for clustering (gemini = Google's Gemini API; uses GEMINI_API_KEY)
    embedding_provider: str = "gemini"
    embedding_model: str = "gemini-embedding-2"
    embedding_dims: int = 768
    # clustering: baseline "threshold" (nearest-neighbour groups) or "agglomerative"
    # (average linkage). Similarity is cosine of submission vectors; NOT a probability that
    # grades are equal: calibrate on teacher-approved grades (GET /grouping/{id}/evaluation).
    cluster_method: str = "agglomerative"
    cluster_similarity: float = 0.93
    cluster_min_size: int = 2
    # verification of cluster members in the API modes (a lighter call than full grading)
    verify_claude_model: str = "claude-haiku-5-5"
    verify_gemini_model: str = ""  # "" = the grading model
    # Claude app: students per chat before Claude suggests continuing in a new chat
    claude_app_batch_size: int = 10
    # assignments with several questions (app/grading/segmentation.py, references.py)
    segment_method: str = "auto"  # auto | llm | embedding: how pages are matched to questions
    segment_side: int = 768  # page size sent for matching pages to questions
    reference_token_budget: int = 0  # >0: cap on reference-page tokens per question (needs embeddings)
    reference_max_pages: int = 40
    rag_top_k: int = 3  # reference pages kept per rubric criterion (0 = send every page of the question)
    rag_query: str = "criterion"  # criterion (same pages for every student, cache-friendly) | answer

    # storage page (app/storage_admin.py): free-tier sizes; a warning shows at storage_warn_pct
    db_limit_mb: float = 500  # Neon free
    files_limit_mb: float = 1024  # Supabase Storage free
    storage_warn_pct: int = 80
    storage_idle_days: int = 30  # assignments untouched this long are suggested for removal

    # predicted grades (app/grading/prediction.py), Claude-app grading: Claude grades
    # prediction_budget_pct of the class; everyone else gets the similarity-weighted average
    # of the prediction_k most similar students Claude graded, rounded up by the error
    # measured on the graded ones (never above full marks). off = Claude grades everyone.
    # Not used while REPRESENTATIVE_GRADING=on.
    predicted_grading: str = "on"
    prediction_budget_pct: float = 35
    prediction_k: int = 3
    prediction_seed_share: float = 0.6  # of the budget spent on covering different answers first

    classroom_profile_dir: Path = Path("./classroom_profile")
    publish_output_dir: Path = Path("./publish_output")


@lru_cache
def get_settings() -> Settings:
    return Settings()
