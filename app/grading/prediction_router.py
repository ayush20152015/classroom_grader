"""Testing predicted grades on an assignment Claude already graded (app/grading/prediction.py)."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import workqueue
from app.answer_key.router import latest_key
from app.auth.router import current_user
from app.db import get_db
from app.grading import prediction
from app.models import Job, Submission, User

router = APIRouter(prefix="/prediction", tags=["prediction"], dependencies=[Depends(current_user)])


def prepare(db: Session, cw: str, user_id: int) -> dict:
    """Queue transcripts for every turned-in submission that has none (or an old one)."""
    if latest_key(db, cw) is None:
        raise HTTPException(404, "Save an answer key for this assignment first")
    if existing := workqueue.active_group(db, "group", f"predict:{cw}"):
        return {"job_id": existing.id, "queued": None}
    todo = [s for s in db.query(Submission).filter_by(coursework_id=cw)
            if s.status != "no_response" and not s.files_removed and not prediction.has_transcript(s)]
    if not todo:
        return {"job_id": None, "queued": 0}
    parent = Job(kind="group", ref=f"predict:{cw}", label="transcribe", user_id=user_id, status="queued")
    db.add(parent)
    db.commit()
    for s in todo:
        db.add(Job(kind="transcribe", ref=cw, label=s.student_name, user_id=user_id, group_id=parent.id,
                   payload={"submission_id": s.id}))
    parent.status = "done"
    db.commit()
    workqueue.notify()
    return {"job_id": parent.id, "queued": len(todo)}


@router.get("/{coursework_id}")
def prediction_status(coursework_id: str, db: Session = Depends(get_db)):
    job = workqueue.active_group(db, "group", f"predict:{coursework_id}")
    return prediction.status(db, coursework_id) | {"job_id": job.id if job else None}


@router.post("/{coursework_id}/prepare", status_code=202)
def prediction_prepare(coursework_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    return prepare(db, coursework_id, user.id)


@router.get("/{coursework_id}/replay")
def prediction_replay(coursework_id: str, budget: float = 25, db: Session = Depends(get_db)):
    if not 1 <= budget <= 90:
        raise HTTPException(422, "budget is a percentage between 1 and 90")
    try:
        return prediction.replay(db, coursework_id, budget)
    except ValueError as e:
        raise HTTPException(404, str(e))
