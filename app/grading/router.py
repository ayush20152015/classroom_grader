from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.answer_key.router import latest_key
from app.auth.router import current_user
from app.db import get_db
from app.grading.grader import GradingError, grade
from app.grading.normalize import normalized_score
from app.models import AnswerKey, Grade, Submission

router = APIRouter(prefix="/grades", tags=["grading"], dependencies=[Depends(current_user)])


class GradeRequest(BaseModel):
    coursework_id: str
    submission_id: str


class BatchRequest(BaseModel):
    coursework_id: str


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
    }


def _grade_one(db: Session, key, sub: Submission) -> Grade:
    o = grade(key, sub)
    g = db.query(Grade).filter_by(submission_id=sub.id).one_or_none() or Grade(submission_id=sub.id)
    g.answer_key_id = key.id
    g.score, g.max_marks, g.normalized = o.score, o.max_marks, o.normalized
    g.breakdown, g.needs_review, g.review_reasons = o.breakdown, o.needs_review, o.review_reasons
    g.approved = not o.needs_review  # clean grades are auto-approved; flagged ones wait for the teacher
    db.add(g)
    db.commit()
    return g


def _key_or_404(db, coursework_id):
    key = latest_key(db, coursework_id)
    if key is None:
        raise HTTPException(404, "No answer key uploaded for this assignment")
    return key


@router.post("")
def grade_submission(req: GradeRequest, db: Session = Depends(get_db)):
    key = _key_or_404(db, req.coursework_id)
    sub = db.get(Submission, req.submission_id)
    if sub is None or sub.coursework_id != req.coursework_id:
        raise HTTPException(404, "Submission not found: sync submissions first")
    try:
        return _serialize(_grade_one(db, key, sub), sub)
    except GradingError as e:
        raise HTTPException(502, str(e))


@router.post("/batch")
def grade_all(req: BatchRequest, db: Session = Depends(get_db)):
    key = _key_or_404(db, req.coursework_id)
    out, failed = [], []
    for sub in db.query(Submission).filter_by(coursework_id=req.coursework_id).all():
        try:
            out.append(_serialize(_grade_one(db, key, sub), sub))
        except GradingError as e:
            failed.append({"submission_id": sub.id, "student": sub.student_name, "error": str(e)})
    return {"graded": out, "failed": failed}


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
