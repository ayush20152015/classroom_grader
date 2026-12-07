from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.auth.router import current_user, google_credentials
from app.config import get_settings
from app.db import get_db
from app.models import Submission
from app.submissions import ocr
from app.submissions.classroom import ClassroomClient, drive_file_ids, map_status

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


@router.post("/courses/{course_id}/assignments/{coursework_id}/sync")
def sync_submissions(
    course_id: str, coursework_id: str, creds=Depends(google_credentials), db: Session = Depends(get_db)
):
    """Fetch submissions + attachments from Classroom and OCR them."""
    client = ClassroomClient(creds)
    names = client.students(course_id)
    base = get_settings().storage_dir / "submissions" / coursework_id
    synced = []

    for s in client.submissions(course_id, coursework_id):
        status = map_status(s)
        text, diagrams, conf = "", [], 1.0
        if status != "no_response":
            sub_dir = base / s["id"]
            files = [client.download(fid, sub_dir / "raw") for fid in drive_file_ids(s)]
            if files:
                r = ocr.extract(files, sub_dir / "diagrams")
                text, diagrams, conf = r.text, r.diagram_paths, r.confidence

        row = db.get(Submission, s["id"]) or Submission(id=s["id"])
        row.course_id, row.coursework_id = course_id, coursework_id
        row.student_id, row.student_name = s["userId"], names.get(s["userId"], s["userId"])
        row.status, row.text, row.diagram_paths, row.ocr_confidence = status, text, diagrams, conf
        db.add(row)
        synced.append(row.id)

    db.commit()
    return {"synced": len(synced)}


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
            "images": r.diagram_paths,
            "ocr_confidence": r.ocr_confidence,
        }
        for r in rows
    ]
