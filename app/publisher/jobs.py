"""Service V job runner: one background worker, one job at a time.

A single worker matters: two browser jobs sharing one signed-in profile would
fight over it. For a multi-machine setup swap this for RQ/Celery with a
concurrency of 1 on the browser queue.
"""

import queue
import threading

from sqlalchemy.orm import Session

from app.auth.google import decrypt_credentials, fresh
from app.config import get_settings
from app.db import SessionLocal
from app.models import Grade, PublishJob, Submission, User
from app.publisher.api_writer import publish_api
from app.publisher.browser_writer import publish_browser
from app.publisher.csv_export import write_csv
from app.publisher.types import GradeToPublish, NeedsLogin
from app.submissions.classroom import ClassroomClient

_queue: "queue.Queue[int]" = queue.Queue()
_cancelled: set[int] = set()
_started = False
_lock = threading.Lock()


def choose_method(coursework: dict) -> str:
    """API can only grade coursework created by this Google Cloud project."""
    return "api" if coursework.get("associatedWithDeveloper") else "browser"


def approved_grades(db: Session, coursework_id: str) -> tuple[list[GradeToPublish], list[str]]:
    rows = (
        db.query(Grade, Submission)
        .join(Submission, Grade.submission_id == Submission.id)
        .filter(Submission.coursework_id == coursework_id)
        .all()
    )
    ready = [GradeToPublish(s.id, s.student_name, g.score) for g, s in rows if g.approved]
    held = [s.student_name for g, s in rows if not g.approved]
    return ready, held


def enqueue(job_id: int):
    start_worker()
    _queue.put(job_id)


def cancel(job_id: int):
    _cancelled.add(job_id)


def start_worker():
    global _started
    with _lock:
        if not _started:
            threading.Thread(target=_loop, daemon=True, name="publisher").start()
            _started = True


def _loop():
    while True:
        job_id = _queue.get()
        try:
            run_job(job_id)
        finally:
            _queue.task_done()


def run_job(job_id: int):
    db = SessionLocal()
    job = db.get(PublishJob, job_id)
    try:
        if job_id in _cancelled:
            job.status = "cancelled"
            return
        job.status = "running"
        db.commit()

        user = db.get(User, job.user_id)
        client = ClassroomClient(fresh(decrypt_credentials(user.encrypted_token)))
        cw = client.get_coursework(job.course_id, job.coursework_id)
        job.method = choose_method(cw)

        grades, held = approved_grades(db, job.coursework_id)
        out_dir = get_settings().publish_output_dir / f"job_{job.id}"
        job.csv_path = str(write_csv(grades, out_dir / "grades.csv"))  # backup on every run
        db.commit()

        dry = job.mode == "dry_run"
        if job.method == "api":
            results = publish_api(client, job.course_id, job.coursework_id, grades, dry)
        else:
            results = publish_browser(
                job.course_id, cw["title"], grades, dry, out_dir,
                should_cancel=lambda: job_id in _cancelled,
            )

        job.results = [r.as_dict() for r in results] + [
            {"submission_id": "", "student": n, "score": None, "result": "skipped",
             "detail": "not approved yet", "screenshot": ""}
            for n in held
        ]
        job.status = "cancelled" if job_id in _cancelled else "done"
    except NeedsLogin as e:
        job.status, job.error = "needs_login", str(e)
    except Exception as e:
        job.status, job.error = "failed", f"{type(e).__name__}: {e}"
    finally:
        db.commit()
        db.close()
