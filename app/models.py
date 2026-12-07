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


class PublishJob(Base):
    __tablename__ = "publish_jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    course_id: Mapped[str] = mapped_column(String)
    coursework_id: Mapped[str] = mapped_column(String)
    mode: Mapped[str] = mapped_column(String)  # dry_run | live
    method: Mapped[str] = mapped_column(String, default="")  # api | browser
    status: Mapped[str] = mapped_column(String, default="queued")
    # queued | running | done | failed | needs_login | cancelled
    results: Mapped[list] = mapped_column(JSON, default=list)
    csv_path: Mapped[str] = mapped_column(String, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
