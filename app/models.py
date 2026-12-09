from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def _now():
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String, unique=True)
    encrypted_token: Mapped[str] = mapped_column(Text)  # Fernet-encrypted Google credentials JSON


class AnswerKey(Base):
    __tablename__ = "answer_keys"
    id: Mapped[int] = mapped_column(primary_key=True)
    course_id: Mapped[str] = mapped_column(String)
    coursework_id: Mapped[str] = mapped_column(String, index=True)
    question: Mapped[str] = mapped_column(Text, default="")
    reference_answer: Mapped[str] = mapped_column(Text, default="")
    total_marks: Mapped[float] = mapped_column(Float)
    min_marks: Mapped[float] = mapped_column(Float, default=0)
    rubric: Mapped[list] = mapped_column(JSON)  # list[RubricItem] as dicts
    diagram_paths: Mapped[list] = mapped_column(JSON, default=list)
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Submission(Base):
    __tablename__ = "submissions"
    id: Mapped[str] = mapped_column(String, primary_key=True)  # Classroom submission id
    course_id: Mapped[str] = mapped_column(String)
    coursework_id: Mapped[str] = mapped_column(String, index=True)
    student_id: Mapped[str] = mapped_column(String)
    student_name: Mapped[str] = mapped_column(String, default="")
    status: Mapped[str] = mapped_column(String)  # turned_in | no_response | late
    text: Mapped[str] = mapped_column(Text, default="")  # typed answer, if any
    file_paths: Mapped[list] = mapped_column(JSON, default=list)  # pages/PDFs Claude reads
    skipped_files: Mapped[list] = mapped_column(JSON, default=list)  # attachments it can't read
    content_hash: Mapped[str | None] = mapped_column(String, nullable=True)  # of the text + files, for caches


class Grade(Base):
    __tablename__ = "grades"
    id: Mapped[int] = mapped_column(primary_key=True)
    submission_id: Mapped[str] = mapped_column(ForeignKey("submissions.id"), unique=True)
    answer_key_id: Mapped[int] = mapped_column(ForeignKey("answer_keys.id"))
    score: Mapped[float] = mapped_column(Float)
    max_marks: Mapped[float] = mapped_column(Float)
    normalized: Mapped[float] = mapped_column(Float)
    breakdown: Mapped[list] = mapped_column(JSON)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    approved: Mapped[bool] = mapped_column(Boolean, default=False)
    review_reasons: Mapped[list] = mapped_column(JSON, default=list)
    model: Mapped[str | None] = mapped_column(String, nullable=True)  # which model graded it
    feedback: Mapped[str | None] = mapped_column(Text, nullable=True)  # for the student (Claude app grades)
    # provenance (docs/grading-architecture-plan.md). grading_mode: individual |
    # representative | verified_reuse; None = graded before these were recorded (individual)
    grading_mode: Mapped[str | None] = mapped_column(String, nullable=True)
    cluster_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cluster_id: Mapped[str | None] = mapped_column(String, nullable=True)
    representative_submission_id: Mapped[str | None] = mapped_column(String, nullable=True)
    verification: Mapped[list | None] = mapped_column(JSON, nullable=True)  # per-criterion verdicts
    shadow: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # what reuse would have done (shadow mode)
    prompt_version: Mapped[str | None] = mapped_column(String, nullable=True)
    usage: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # tokens spent on this grade
    model_score: Mapped[float | None] = mapped_column(Float, nullable=True)  # before any teacher change
    teacher_changed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class ConnectorKey(Base):
    """A teacher's link for the Claude app connector. Only a hash of the secret is kept."""

    __tablename__ = "connector_keys"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String, unique=True)
    kind: Mapped[str | None] = mapped_column(String, nullable=True)  # connector (None) | helper
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PublishJob(Base):
    __tablename__ = "publish_jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    course_id: Mapped[str] = mapped_column(String)
    coursework_id: Mapped[str] = mapped_column(String)
    mode: Mapped[str] = mapped_column(String)  # dry_run | live
    method: Mapped[str] = mapped_column(String, default="")  # api | browser | helper
    status: Mapped[str] = mapped_column(String, default="queued")
    # queued | running | waiting_for_helper | done | failed | needs_login | cancelled
    assignment_title: Mapped[str | None] = mapped_column(String, nullable=True)  # gradebook column
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    diagnostics: Mapped[list | None] = mapped_column(JSON, nullable=True)  # what the helper saw, when it failed
    results: Mapped[list] = mapped_column(JSON, default=list)
    csv_path: Mapped[str] = mapped_column(String, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Job(Base):
    """A unit of background work in the shared queue (see app/workqueue.py).

    Any worker on any server can claim a queued job, so nothing lives only in
    one process's memory. Batches are a parent row plus children with group_id.
    """

    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String, index=True)  # sync | sync_one | grade | publish | group
    ref: Mapped[str] = mapped_column(String, default="", index=True)  # coursework id, for de-duplication
    label: Mapped[str] = mapped_column(String, default="")  # e.g. student name, shown in progress
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    group_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String, default="queued", index=True)
    # queued | running | done | failed | cancelled
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    run_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # waiting (e.g. AI quota)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class SubmissionEmbedding(Base):
    """One vector per page (page >= 1), typed answer (page 0) or whole submission (page -1,
    the normalised mean). Only ever compared with vectors of the same model, dimensions and
    preprocessing version."""

    __tablename__ = "submission_embeddings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    submission_id: Mapped[str] = mapped_column(String, index=True)
    coursework_id: Mapped[str] = mapped_column(String, index=True)
    page_number: Mapped[int] = mapped_column(Integer)  # -1 whole, 0 typed text, 1.. pages
    modality: Mapped[str] = mapped_column(String)  # text | image | mixed
    content_hash: Mapped[str] = mapped_column(String, index=True)
    embedding_model: Mapped[str] = mapped_column(String)
    dims: Mapped[int] = mapped_column(Integer)
    preprocessing_version: Mapped[str] = mapped_column(String)
    source_type: Mapped[str] = mapped_column(String, default="student_answer")
    info: Mapped[dict] = mapped_column(JSON, default=dict)  # e.g. {"blank": true}
    vector: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ClusterRun(Base):
    """Groups of likely-similar submissions for one assignment and answer-key version."""

    __tablename__ = "cluster_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    coursework_id: Mapped[str] = mapped_column(String, index=True)
    answer_key_id: Mapped[int] = mapped_column(Integer)
    embedding_model: Mapped[str] = mapped_column(String)
    preprocessing_version: Mapped[str] = mapped_column(String)
    method: Mapped[str] = mapped_column(String)
    threshold: Mapped[float] = mapped_column(Float)
    # [{"cluster_id", "medoid", "members": [{"submission_id", "similarity"}]}]
    clusters: Mapped[list] = mapped_column(JSON, default=list)
    outliers: Mapped[list] = mapped_column(JSON, default=list)  # [{"submission_id", "reason"}]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class UsageEvent(Base):
    """Tokens spent (measured, or estimated where the API doesn't say), per step."""

    __tablename__ = "usage_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    coursework_id: Mapped[str] = mapped_column(String, index=True)
    submission_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # grade | verify | embed | read_submission | get_answer_key
    kind: Mapped[str] = mapped_column(String)
    model: Mapped[str] = mapped_column(String, default="")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    estimated: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
