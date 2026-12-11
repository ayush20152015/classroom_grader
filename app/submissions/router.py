from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.access import course_access, course_coursework_access
from app.auth.router import current_user, google_credentials
from app.db import get_db
from app.models import Submission, User
from app import workqueue
from app.submissions.classroom import ClassroomClient

router = APIRouter(tags=["submissions"])


@router.get("/courses")
def list_courses(creds=Depends(google_credentials)):
    return [{"id": c["id"], "name": c["name"]} for c in ClassroomClient(creds).courses()]


def remember_titles(db: Session, course_id: str, works: list[dict]) -> None:
    """Keep assignment names for the storage page (best effort)."""
    from datetime import datetime, timezone
    from app.models import AssignmentInfo
    try:
        have = {i.coursework_id: i for i in db.query(AssignmentInfo).filter(
            AssignmentInfo.coursework_id.in_([w["id"] for w in works if w.get("id")]))}
        for w in works:
            if not w.get("id"):
                continue
            row = have.get(w["id"]) or AssignmentInfo(coursework_id=w["id"])
            row.course_id, row.title, row.updated_at = course_id, w.get("title", ""), datetime.now(timezone.utc)
            db.add(row)
        db.commit()
    except Exception:
        db.rollback()


@router.get("/courses/{course_id}/assignments", dependencies=[Depends(course_access)])
def list_assignments(course_id: str, creds=Depends(google_credentials), db: Session = Depends(get_db)):
    works = ClassroomClient(creds).coursework(course_id)
    remember_titles(db, course_id, works)
    return [
        {
            "id": w["id"],
            "title": w["title"],
            "max_points": w.get("maxPoints"),
            # True → created by this app, so the API can set grades (Service V)
            "app_created": w.get("associatedWithDeveloper", False),
        }
        for w in works
    ]


@router.post("/courses/{course_id}/assignments/{coursework_id}/sync", status_code=202,
             dependencies=[Depends(course_coursework_access)])
def sync_submissions(
    course_id: str, coursework_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)
):
    """Queue a fetch of submissions + attachments; poll GET /jobs/{job_id}."""
    job = workqueue.active_group(db, "sync", coursework_id) or workqueue.enqueue(
        db, "sync", ref=coursework_id, label="fetch", user_id=user.id,
        payload={"course_id": course_id, "coursework_id": coursework_id},
    )
    return {"job_id": job.id}


@router.get("/courses/{course_id}/assignments/{coursework_id}/submissions",
            dependencies=[Depends(course_coursework_access)])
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
