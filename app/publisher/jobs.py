"""Service V: publishing runs as a "publish" job in the shared queue.

The API path runs on any worker. The browser path needs a Chrome signed in to the
teacher's Google account: where Playwright is installed (the teacher's own computer
running the app) it runs here; on a hosted server the job waits for the publisher
helper on the teacher's computer (app/publisher/helper_api.py).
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


def waiting_results(grades: list[GradeToPublish]) -> list[PublishResult]:
    return [PublishResult(g.submission_id, g.student, g.score, "waiting",
                          "for the publisher helper (or type it into the gradebook)") for g in grades]


def held_results(held: list[str]) -> list[dict]:
    return [{"submission_id": "", "student": n, "score": None, "result": "skipped",
             "detail": "not approved yet", "screenshot": ""} for n in held]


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
    job.status = "cancelled" if job.status in ("queued", "waiting_for_helper") else job.status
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
        job.assignment_title = cw.get("title", "")
        from app.submissions.router import remember_titles
        remember_titles(db, job.course_id, [cw])
        if job.method == "browser" and not browser_available():
            job.method = "helper"

        grades, held = approved_grades(db, job.coursework_id)
        out_dir = Path(tempfile.mkdtemp(prefix=f"publish_{job.id}_"))
        csv_file = write_csv(grades, out_dir / "grades.csv")  # backup on every run
        job.csv_path = store().put(f"publish/job_{job.id}/grades.csv", csv_file.read_bytes(), "text/csv")
        db.commit()

        dry = job.mode == "dry_run"
        if job.method == "api":
            results = publish_api(client, job.course_id, job.coursework_id, grades, dry)
        elif job.method == "helper":  # the helper claims it from /helper/next
            job.results = [r.as_dict() for r in waiting_results(grades)] + held_results(held)
            job.status = "cancelled" if cancelled() else "waiting_for_helper"
            return
        else:
            results = publish_browser(
                job.course_id, cw["title"], grades, dry, out_dir,
                should_cancel=cancelled, coursework_id=job.coursework_id,
            )

        job.results = [r.as_dict() for r in results] + held_results(held)
        job.status = "cancelled" if cancelled() else "done"
    except NeedsLogin as e:
        job.status, job.error = "needs_login", str(e)
    except Exception as e:
        job.status, job.error = "failed", f"{type(e).__name__}: {e}"
    finally:
        db.commit()
        db.close()
