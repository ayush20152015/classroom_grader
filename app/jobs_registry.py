"""Handlers for each kind of background job (run by app.workqueue workers)."""

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from app.answer_key.router import latest_key
from app.auth.google import decrypt_credentials, fresh
from app.grading.grader import GradingError
from app.grading.providers import RateLimited
from app.models import Job, Submission, User
from app.storage import store
from app.submissions import files as subfiles
from app.submissions.classroom import ClassroomClient, drive_file_ids, map_status
from app.workqueue import Defer, defer_kind, handler, notify


def _client(db: Session, job: Job) -> ClassroomClient:
    user = db.get(User, job.user_id)
    return ClassroomClient(fresh(decrypt_credentials(user.encrypted_token)))


# ---------- fetching submissions ----------

@handler("sync")
def sync(db: Session, job: Job):
    """List an assignment's submissions and queue one job per student."""
    p = job.payload
    client = _client(db, job)
    names = client.students(p["course_id"])
    for s in sorted(client.submissions(p["course_id"], p["coursework_id"]), key=lambda x: x["id"]):
        name = names.get(s["userId"], s["userId"])
        db.add(Job(kind="sync_one", ref=p["coursework_id"], label=name, user_id=job.user_id, group_id=job.id,
                   payload={"course_id": p["course_id"], "coursework_id": p["coursework_id"], "name": name, "sub": s}))
    db.commit()
    notify()


def _already_synced(db: Session, s: dict) -> bool:
    """Saved before with every attachment accounted for and its pages still in storage."""
    row = db.get(Submission, s["id"])
    if not row or row.status != map_status(s):
        return False
    if row.status == "no_response":
        return True
    skipped = row.skipped_files or []
    if any("download failed" in x for x in skipped):
        return False
    return len(row.file_paths) + len(skipped) == len(drive_file_ids(s)) and all(store().exists(k) for k in row.file_paths)


@handler("sync_one")
def sync_one(db: Session, job: Job):
    p, s = job.payload, job.payload["sub"]
    if _already_synced(db, s):
        return
    status = map_status(s)
    keys, skipped = [], []
    if status != "no_response":
        client = _client(db, job)
        with tempfile.TemporaryDirectory() as tmp:
            tmp, downloaded = Path(tmp), []
            for fid in drive_file_ids(s):
                try:
                    downloaded.append(client.download(fid, tmp / "raw"))
                except Exception as e:  # one bad file shouldn't lose the rest
                    skipped.append(f"{fid} (download failed: {e})"[:200])
            ready, sk = subfiles.prepare(downloaded, tmp / "pages")
            skipped += sk
            for path in map(Path, ready):
                key = f"submissions/{p['coursework_id']}/{s['id']}/{path.name}"
                keys.append(store().put(key, path.read_bytes()))
    row = db.get(Submission, s["id"]) or Submission(id=s["id"])
    row.course_id, row.coursework_id = p["course_id"], p["coursework_id"]
    row.student_id, row.student_name = s["userId"], p["name"]
    row.status, row.text = status, s.get("shortAnswerSubmission", {}).get("answer", "")
    row.file_paths, row.skipped_files = keys, skipped
    db.add(row)
    db.commit()


# ---------- grading ----------

@handler("grade")
def grade(db: Session, job: Job):
    from app.grading.router import grade_one  # late import: router imports this module's queue

    key = latest_key(db, job.payload["coursework_id"])
    if key is None:
        raise RuntimeError("No answer key for this assignment")
    sub = db.get(Submission, job.payload["submission_id"])
    try:
        grade_one(db, key, sub)
    except RateLimited as e:
        # The quota is shared by every grading job: hold them all, then carry on.
        until = datetime.now(timezone.utc) + timedelta(seconds=e.retry_after)
        reason = "Waiting for the AI's daily free quota to reset" if e.daily else "Waiting for the AI's per-minute limit"
        defer_kind(db, "grade", until, reason)
        raise Defer(e.retry_after, reason) from e
    except GradingError as e:
        raise RuntimeError(str(e)) from e


# ---------- publishing ----------

@handler("publish")
def publish(db: Session, job: Job):
    from app.publisher.jobs import run_job

    run_job(job.payload["publish_job_id"], queue_job_id=job.id)
