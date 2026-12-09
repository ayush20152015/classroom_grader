"""Service V: publishing runs as a "publish" job in the shared queue.

The browser path needs the one signed-in Chrome profile, so run it where that
profile lives (your own computer); the API path runs on any worker.
"""

import importlib.util
import tempfile
from pathlib import Path

from sqlalchemy.orm import Session

from app import workqueue

from app.auth.google import decrypt_credentials, fresh
from app.db import SessionLocal
from app.models import Grade, Job, PublishJob, Submission, User
from app.publisher.api_writer import publish_api
from app.publisher.browser_writer import publish_browser
from app.publisher.csv_export import write_csv
from app.publisher.types import GradeToPublish, NeedsLogin, PublishResult
from app.storage import store
from app.submissions.classroom import ClassroomClient


def choose_method(coursework: dict) -> str:
    """API can only grade coursework created by this Google Cloud project."""
    return "api" if coursework.get("associatedWithDeveloper") else "browser"


def browser_available() -> bool:
    """The browser publisher needs Playwright (and a signed-in Chrome profile). Hosted
    servers like Render have neither, and must never sign in to a teacher's Google."""
    return importlib.util.find_spec("playwright") is not None


def manual_results(grades: list[GradeToPublish]) -> list[PublishResult]:
    return [PublishResult(g.submission_id, g.student, g.score, "enter_by_hand",
                          "type this into the Classroom gradebook") for g in grades]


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


def enqueue(db: Session, job: PublishJob) -> Job:
    return workqueue.enqueue(db, "publish", ref=job.coursework_id, label=f"publish {job.mode}",
                             user_id=job.user_id, payload={"publish_job_id": job.id})


def cancel(db: Session, job: PublishJob):
    job.status = "cancelled" if job.status == "queued" else job.status
    for q in db.query(Job).filter_by(kind="publish", ref=job.coursework_id).filter(Job.status.in_(workqueue.ACTIVE)):
        if q.payload.get("publish_job_id") == job.id:
            q.status = "cancelled"
    db.commit()


def run_job(job_id: int, queue_job_id: int | None = None):
    db = SessionLocal()
    job = db.get(PublishJob, job_id)
    try:
        cancelled = (lambda: workqueue.is_cancelled(queue_job_id)) if queue_job_id else (lambda: False)
        if job.status == "cancelled" or cancelled():
            job.status = "cancelled"
            return
        job.status = "running"
        db.commit()

        user = db.get(User, job.user_id)
        client = ClassroomClient(fresh(decrypt_credentials(user.encrypted_token)))
        cw = client.get_coursework(job.course_id, job.coursework_id)
        job.method = choose_method(cw)
        if job.method == "browser" and not browser_available():
            job.method = "manual"

        grades, held = approved_grades(db, job.coursework_id)
        out_dir = Path(tempfile.mkdtemp(prefix=f"publish_{job.id}_"))
        csv_file = write_csv(grades, out_dir / "grades.csv")  # backup on every run
        job.csv_path = store().put(f"publish/job_{job.id}/grades.csv", csv_file.read_bytes(), "text/csv")
        db.commit()

        dry = job.mode == "dry_run"
        if job.method == "api":
            results = publish_api(client, job.course_id, job.coursework_id, grades, dry)
        elif job.method == "manual":
            results = manual_results(grades)
        else:
            results = publish_browser(
                job.course_id, cw["title"], grades, dry, out_dir,
                should_cancel=cancelled,
            )

        job.results = [r.as_dict() for r in results] + [
            {"submission_id": "", "student": n, "score": None, "result": "skipped",
             "detail": "not approved yet", "screenshot": ""}
            for n in held
        ]
        job.status = "cancelled" if cancelled() else "done"
    except NeedsLogin as e:
        job.status, job.error = "needs_login", str(e)
    except Exception as e:
        job.status, job.error = "failed", f"{type(e).__name__}: {e}"
    finally:
        db.commit()
        db.close()
