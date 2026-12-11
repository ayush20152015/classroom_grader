from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.access import require_coursework
from app.auth.router import current_user
from app.db import get_db
from app.models import PublishJob, User
from app.publisher import jobs
from app.publisher.browser_selectors import gradebook_url, student_work_url
from app.storage import store

router = APIRouter(prefix="/publish", tags=["publisher"])


class PublishRequest(BaseModel):
    course_id: str
    coursework_id: str
    mode: Literal["dry_run", "live"] = "dry_run"


@router.post("", status_code=202)
def publish(req: PublishRequest, db: Session = Depends(get_db), user: User = Depends(current_user)):
    require_coursework(db, user, req.coursework_id, req.course_id)
    if req.mode == "live":
        last_dry = (
            db.query(PublishJob)
            .filter_by(coursework_id=req.coursework_id, mode="dry_run", status="done")
            .first()
        )
        if last_dry is None:
            raise HTTPException(409, "Run a dry_run for this assignment first and check its results")
    job = PublishJob(user_id=user.id, course_id=req.course_id, coursework_id=req.coursework_id, mode=req.mode)
    db.add(job)
    db.commit()
    jobs.enqueue(db, job)
    return {"job_id": job.id}


def _own_job(db, job_id, user) -> PublishJob:
    job = db.get(PublishJob, job_id)
    if job is None or job.user_id != user.id:
        raise HTTPException(404, "Job not found")
    return job


@router.get("/{job_id}")
def status(job_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    job = _own_job(db, job_id, user)
    return {
        "job_id": job.id,
        "status": job.status,
        "mode": job.mode,
        "method": job.method,
        "results": job.results,
        "error": job.error,
        "csv_url": f"/publish/{job.id}/csv" if job.csv_path else None,
        "gradebook_url": gradebook_url(job.course_id),
        "student_work_url": student_work_url(job.course_id, job.coursework_id),
        "diagnostics": [{"name": d["name"], "url": f"/publish/{job.id}/diagnostic/{d['name']}"}
                        for d in (job.diagnostics or [])],
    }


@router.get("/{job_id}/diagnostic/{name}")
def diagnostic(job_id: int, name: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    job = _own_job(db, job_id, user)
    d = next((d for d in (job.diagnostics or []) if d["name"] == name), None)
    if d is None:
        raise HTTPException(404, "No such file")
    kind = "image/png" if name.endswith(".png") else "text/plain; charset=utf-8"
    return Response(store().get(d["path"]), media_type=kind)


@router.get("/{job_id}/csv")
def csv(job_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    job = _own_job(db, job_id, user)
    if not job.csv_path:
        raise HTTPException(404, "No CSV yet")
    return Response(
        store().get(job.csv_path), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="grades_{job.coursework_id}.csv"'},
    )


@router.post("/{job_id}/cancel")
def cancel(job_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    jobs.cancel(db, _own_job(db, job_id, user))
    return {"ok": True}
