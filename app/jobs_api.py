from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import workqueue
from app.auth.router import current_user
from app.db import get_db
from app.models import Job, User

router = APIRouter(prefix="/jobs", tags=["jobs"])


def _own(db: Session, job_id: int, user: User) -> Job:
    job = db.get(Job, job_id)
    if job is None or job.user_id != user.id:
        raise HTTPException(404, "Job not found")
    return job


@router.get("/{job_id}")
def job_progress(job_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    return workqueue.progress(db, _own(db, job_id, user))


@router.post("/{job_id}/cancel")
def cancel_job(job_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    workqueue.cancel(db, _own(db, job_id, user))
    return {"ok": True}
