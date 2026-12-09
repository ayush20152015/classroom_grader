from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import workqueue
from app.answer_key.router import latest_key
from app.auth.router import current_user
from app.config import get_settings
from app.db import get_db
from app.grading.grader import GradingError, grade
from app.grading.normalize import normalized_score
from app.models import AnswerKey, Grade, Job, Submission, User

router = APIRouter(prefix="/grades", tags=["grading"], dependencies=[Depends(current_user)])


class GradeRequest(BaseModel):
    coursework_id: str
    submission_id: str


def _serialize(g: Grade, sub: Submission) -> dict:
    return {
        "submission_id": g.submission_id,
        "student": sub.student_name,
        "score": g.score,
        "max": g.max_marks,
        "normalized": g.normalized,
        "breakdown": g.breakdown,
        "needs_review": g.needs_review,
        "review_reasons": g.review_reasons,
        "approved": g.approved,
        "model": g.model or "",
        "feedback": g.feedback or "",
    }


def grade_one(db: Session, key, sub: Submission) -> Grade:
    o = grade(key, sub)
    g = db.query(Grade).filter_by(submission_id=sub.id).one_or_none() or Grade(submission_id=sub.id)
    g.answer_key_id = key.id
    g.score, g.max_marks, g.normalized = o.score, o.max_marks, o.normalized
    g.breakdown, g.needs_review, g.review_reasons = o.breakdown, o.needs_review, o.review_reasons
    g.model = o.model
    g.approved = not o.needs_review  # clean grades are auto-approved; flagged ones wait for the teacher
    db.add(g)
    db.commit()
    return g


def _claude_app_mode():
    if get_settings().llm_provider == "claude_app":
        raise HTTPException(409, "Grading happens in the Claude app: open Claude and ask it to grade this "
                                 "assignment (see Connect Claude).")


def _key_or_404(db, coursework_id):
    key = latest_key(db, coursework_id)
    if key is None:
        raise HTTPException(404, "No answer key uploaded for this assignment")
    return key


@router.post("")
def grade_submission(req: GradeRequest, db: Session = Depends(get_db)):
    _claude_app_mode()
    key = _key_or_404(db, req.coursework_id)
    sub = db.get(Submission, req.submission_id)
    if sub is None or sub.coursework_id != req.coursework_id:
        raise HTTPException(404, "Submission not found: sync submissions first")
    try:
        return _serialize(grade_one(db, key, sub), sub)
    except GradingError as e:
        raise HTTPException(502, str(e))


class BatchRequest(BaseModel):
    coursework_id: str
    # which submissions to grade; omitted = every one that has no grade yet
    submission_ids: list[str] | None = None


@router.post("/batch", status_code=202)
def grade_all(req: BatchRequest, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Queue grading jobs (one per submission); poll GET /jobs/{job_id}."""
    _claude_app_mode()
    _key_or_404(db, req.coursework_id)
    if existing := workqueue.active_group(db, "group", f"grade:{req.coursework_id}"):
        return {"job_id": existing.id}
    subs = db.query(Submission).filter_by(coursework_id=req.coursework_id)
    if req.submission_ids is not None:
        subs = subs.filter(Submission.id.in_(req.submission_ids))
    else:
        graded = select(Grade.submission_id)
        subs = subs.filter(Submission.id.not_in(graded))
    parent = Job(kind="group", ref=f"grade:{req.coursework_id}", label="grade", user_id=user.id, status="queued")
    db.add(parent)
    db.commit()
    for sub in subs.order_by(Submission.student_name):
        db.add(Job(kind="grade", ref=req.coursework_id, label=sub.student_name, user_id=user.id, group_id=parent.id,
                   payload={"coursework_id": req.coursework_id, "submission_id": sub.id}))
    parent.status = "done"  # the batch is finished once its children are
    db.commit()
    workqueue.notify()
    return {"job_id": parent.id}


@router.get("/assignment/{coursework_id}")
def assignment_grades(coursework_id: str, db: Session = Depends(get_db)):
    """Every synced submission for an assignment, with its grade if it has one."""
    subs = db.query(Submission).filter_by(coursework_id=coursework_id).order_by(Submission.student_name).all()
    grades = {g.submission_id: g for g in db.query(Grade).filter(Grade.submission_id.in_([s.id for s in subs]))}
    out = []
    for s in subs:
        g = grades.get(s.id)
        row = _serialize(g, s) if g else {"submission_id": s.id, "student": s.student_name, "score": None}
        row.update(status=s.status, files=len(s.file_paths), skipped_files=s.skipped_files)
        out.append(row)
    return out


@router.get("/review/{coursework_id}")
def review_queue(coursework_id: str, db: Session = Depends(get_db)):
    rows = (
        db.query(Grade, Submission)
        .join(Submission, Grade.submission_id == Submission.id)
        .filter(Submission.coursework_id == coursework_id, Grade.approved.is_(False))
        .all()
    )
    return [_serialize(g, s) for g, s in rows]


class ApproveRequest(BaseModel):
    score: float | None = None  # teacher override


@router.post("/{submission_id}/approve")
def approve(submission_id: str, req: ApproveRequest, db: Session = Depends(get_db)):
    g = db.query(Grade).filter_by(submission_id=submission_id).one_or_none()
    if g is None:
        raise HTTPException(404, "Not graded yet")
    if req.score is not None:
        if not 0 <= req.score <= g.max_marks:
            raise HTTPException(422, f"score must be within 0..{g.max_marks:g}")

        key = db.get(AnswerKey, g.answer_key_id)
        g.score = req.score
        g.normalized = normalized_score(req.score, key.min_marks, key.total_marks)
    g.approved = True
    db.commit()
    return {"ok": True, "score": g.score}
