from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.auth.router import current_user, google_credentials
from app.db import get_db
from app.models import Submission
from app.submissions import sync_jobs
from app.submissions.classroom import ClassroomClient

router = APIRouter(tags=["submissions"])


@router.get("/courses")
def list_courses(creds=Depends(google_credentials)):
    return [{"id": c["id"], "name": c["name"]} for c in ClassroomClient(creds).courses()]


@router.get("/courses/{course_id}/assignments")
def list_assignments(course_id: str, creds=Depends(google_credentials)):
    return [
        {
            "id": w["id"],
            "title": w["title"],
            "max_points": w.get("maxPoints"),
            # True → created by this app, so the API can set grades (Service V)
            "app_created": w.get("associatedWithDeveloper", False),
        }
        for w in ClassroomClient(creds).coursework(course_id)
    ]


@router.post("/courses/{course_id}/assignments/{coursework_id}/sync", status_code=202)
def sync_submissions(course_id: str, coursework_id: str, creds=Depends(google_credentials)):
    """Start fetching submissions + attachments in the background; poll /sync-jobs/{id}."""
    job = sync_jobs.start(creds, course_id, coursework_id)
    return {k: v for k, v in job.items() if not k.startswith("_")}


@router.get("/sync-jobs/{job_id}")
def sync_status(job_id: str, _user=Depends(current_user)):
    job = sync_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "The server restarted during the fetch. Click Fetch again: finished students are kept and it carries on.")
    return {k: v for k, v in job.items() if not k.startswith("_")}


@router.get("/courses/{course_id}/assignments/{coursework_id}/submissions")
def get_submissions(
    course_id: str, coursework_id: str, db: Session = Depends(get_db), _user=Depends(current_user)
):
    rows = db.query(Submission).filter_by(course_id=course_id, coursework_id=coursework_id).all()
    return [
        {
            "id": r.id,
            "name": r.student_name,
            "status": r.status,
            "text": r.text,
            "files": r.file_paths,
            "skipped_files": r.skipped_files,
        }
        for r in rows
    ]
