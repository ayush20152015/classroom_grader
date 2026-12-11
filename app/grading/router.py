from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import workqueue
from app.access import coursework_access, require_coursework, submission_access
from app.answer_key.router import latest_key
from app.auth.router import current_user
from app.config import get_settings
from app.db import get_db
from app.grading.clustering import latest_run
from app.grading.grader import GradingError, grade
from app.grading.normalize import normalized_score
from app.grading.prompts import PROMPT_VERSION
from app.grading.questions import is_multi, questions_of
from app.grading.usage import record as record_usage
from app.grading.usage import summary as usage_summary
from app.models import AnswerKey, Grade, Job, QuestionGrade, Submission, User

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
        "grading_mode": g.grading_mode or "individual",
        "cluster_id": g.cluster_id,
        "representative_submission_id": g.representative_submission_id,
        "verification": g.verification,
        "shadow": g.shadow,
        "teacher_changed": bool(g.teacher_changed),
        "parts": g.parts,
        "prediction": g.prediction,
    }


def save_outcome(db: Session, key, sub: Submission, o, **provenance) -> Grade:
    """Store a grade with where it came from. provenance: grading_mode, cluster_run_id,
    cluster_id, representative_submission_id, verification, shadow, feedback."""
    g = db.query(Grade).filter_by(submission_id=sub.id).one_or_none() or Grade(submission_id=sub.id)
    g.answer_key_id = key.id
    g.score, g.max_marks, g.normalized = o.score, o.max_marks, o.normalized
    g.breakdown, g.needs_review, g.review_reasons = o.breakdown, o.needs_review, o.review_reasons
    g.model = o.model
    g.approved = not o.needs_review  # clean grades are auto-approved; flagged ones wait for the teacher
    g.model_score, g.teacher_changed = o.score, False
    g.prompt_version = PROMPT_VERSION
    g.usage = o.usage.as_dict() if getattr(o, "usage", None) and o.usage.calls else None
    g.grading_mode = provenance.pop("grading_mode", "individual")
    for k in ("cluster_run_id", "cluster_id", "representative_submission_id", "verification", "shadow", "feedback"):
        if k in provenance:
            setattr(g, k, provenance.pop(k))
    if provenance:
        raise TypeError(f"unknown provenance fields: {sorted(provenance)}")
    if getattr(o, "usage", None) and o.usage.calls:
        record_usage(db, sub.coursework_id, "grade", o.usage, sub.id)
    db.add(g)
    db.commit()
    return g


def grade_one(db: Session, key, sub: Submission, skip_clustered: bool = False) -> Grade | None:
    """Grade a submission. Several questions: one question at a time, then combined (None
    while questions are left to their groups' jobs)."""
    if is_multi(key):
        from app.grading.per_question import grade_submission as grade_by_question
        return grade_by_question(db, key, sub, skip_clustered=skip_clustered)
    from app.grading.references import grading_parts
    return save_outcome(db, key, sub, grade(key, sub, parts=grading_parts(db, key, sub)))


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
def grade_submission(req: GradeRequest, db: Session = Depends(get_db), user: User = Depends(current_user)):
    _claude_app_mode()
    require_coursework(db, user, req.coursework_id)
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
    require_coursework(db, user, req.coursework_id)
    key = _key_or_404(db, req.coursework_id)
    from app.grading.references import ensure_index
    ensure_index(db, key, user.id)  # keys saved before indexing existed; grade jobs wait for it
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
    todo = subs.order_by(Submission.student_name).all()
    if removed := [s.student_name for s in todo if s.files_removed]:
        db.delete(parent)
        db.commit()
        raise HTTPException(409, f"Files for {len(removed)} student(s) were removed to free space "
                                 f"({', '.join(removed[:3])}{'…' if len(removed) > 3 else ''}): fetch the "
                                 "submissions from Classroom again first.")
    if req.submission_ids is not None:  # re-grade: start these over, question grades included
        db.query(QuestionGrade).filter(QuestionGrade.submission_id.in_([s.id for s in todo])).delete()
    runs = []
    if get_settings().representative_grading in ("shadow", "on") and req.submission_ids is None:
        runs = [r for qid in ([q["id"] for q in questions_of(key)] or [None])
                if (r := latest_run(db, req.coursework_id, key, qid)) is not None]
    in_cluster: set[str] = set()
    ids = {s.id for s in todo}
    for run in runs:
        for c in run.clusters:
            members = {m["submission_id"] for m in c["members"]}
            if members & ids:
                in_cluster |= members
                where = f"Q{run.question_id} " if run.question_id else ""
                db.add(Job(kind="grade_cluster", ref=req.coursework_id, label=f"{where}group {c['cluster_id']} ({len(members)})",
                           user_id=user.id, group_id=parent.id,
                           payload={"coursework_id": req.coursework_id, "run_id": run.id, "cluster_id": c["cluster_id"]}))
    multi = is_multi(key)
    for sub in todo:
        if sub.id in in_cluster and not multi:
            continue  # graded with its cluster
        # several questions: this job grades the questions not left to a group, then combines
        db.add(Job(kind="grade", ref=req.coursework_id, label=sub.student_name, user_id=user.id, group_id=parent.id,
                   payload={"coursework_id": req.coursework_id, "submission_id": sub.id, "skip_clustered": bool(runs)}))
    parent.status = "done"  # the batch is finished once its children are
    db.commit()
    workqueue.notify()
    return {"job_id": parent.id}


@router.get("/assignment/{coursework_id}", dependencies=[Depends(coursework_access)])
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


@router.get("/usage/{coursework_id}", dependencies=[Depends(coursework_access)])
def assignment_usage(coursework_id: str, db: Session = Depends(get_db)):
    """Tokens spent per step for this assignment, and how its grades were made."""
    return usage_summary(db, coursework_id)


@router.get("/review/{coursework_id}", dependencies=[Depends(coursework_access)])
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


@router.post("/{submission_id}/approve", dependencies=[Depends(submission_access)])
def approve(submission_id: str, req: ApproveRequest, db: Session = Depends(get_db)):
    g = db.query(Grade).filter_by(submission_id=submission_id).one_or_none()
    if g is None:
        raise HTTPException(404, "Not graded yet")
    if req.score is not None:
        if not 0 <= req.score <= g.max_marks:
            raise HTTPException(422, f"score must be within 0..{g.max_marks:g}")

        key = db.get(AnswerKey, g.answer_key_id)
        if abs(req.score - g.score) > 1e-9:
            if g.model_score is None:
                g.model_score = g.score
            g.teacher_changed = True  # ground truth for evaluating reuse (false equivalence)
        g.score = req.score
        g.normalized = normalized_score(req.score, key.min_marks, key.total_marks)
    g.approved = True
    db.commit()
    return {"ok": True, "score": g.score}
