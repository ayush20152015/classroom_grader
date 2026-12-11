"""Similar answers: embed an assignment's submissions, group them, show the groups.

Only active when REPRESENTATIVE_GRADING is shadow or on. Grouping never decides a grade
by itself: grades come from the representative's full grading plus per-member verification.
"""

from types import SimpleNamespace

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.access import coursework_access
from app import workqueue
from app.answer_key.router import latest_key
from app.auth.router import current_user
from app.config import get_settings
from app.db import get_db
from app.grading.clustering import calibrate, cluster_assignment, evaluate, latest_run
from app.grading.usage import summary as usage_summary
from app.grading.questions import label, questions_of
from app.models import ClusterRun, Grade, Job, QuestionGrade, Submission, SubmissionEmbedding, User

router = APIRouter(prefix="/grouping", tags=["grouping"], dependencies=[Depends(current_user), Depends(coursework_access)])


def _enabled():
    if get_settings().representative_grading not in ("shadow", "on"):
        raise HTTPException(409, "Grouping similar answers is turned off (REPRESENTATIVE_GRADING=off)")


def _space():
    st = get_settings()
    return st.embedding_model, st.embedding_dims


def _embedded_ids(db: Session, coursework_id: str) -> set[str]:
    model, dims = _space()
    rows = db.query(SubmissionEmbedding.submission_id).filter_by(
        coursework_id=coursework_id, page_number=-1, embedding_model=model, dims=dims)
    return {r[0] for r in rows}


@router.post("/{coursework_id}/embed")
def embed_all(coursework_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Queue embeddings for every turned-in submission that has none yet."""
    _enabled()
    done = _embedded_ids(db, coursework_id)
    queued = 0
    for sub in db.query(Submission).filter_by(coursework_id=coursework_id):
        if sub.status == "no_response" or sub.id in done:
            continue
        db.add(Job(kind="embed", ref=coursework_id, label=sub.student_name, user_id=user.id,
                   payload={"submission_id": sub.id}))
        queued += 1
    db.commit()
    if queued:
        workqueue.notify()
    return {"queued": queued, "already_embedded": len(done)}


class ClusterRequest(BaseModel):
    method: str | None = None  # agglomerative | threshold
    threshold: float | None = None


@router.post("/{coursework_id}/cluster")
def cluster(coursework_id: str, req: ClusterRequest | None = None, db: Session = Depends(get_db)):
    _enabled()
    key = latest_key(db, coursework_id)
    if key is None:
        raise HTTPException(409, "Save an answer key first: groups are made for one answer key")
    req = req or ClusterRequest()
    if req.method not in (None, "agglomerative", "threshold"):
        raise HTTPException(422, "method must be agglomerative or threshold")
    if req.threshold is not None and not 0 < req.threshold <= 1:
        raise HTTPException(422, "threshold must be between 0 and 1")
    model, dims = _space()
    qs = questions_of(key)
    if not qs:
        return _run_view(db, cluster_assignment(db, coursework_id, key, model, dims, req.method, req.threshold))
    from app.grading.segmentation import current, segment_submission
    for sub in db.query(Submission).filter(Submission.coursework_id == coursework_id, Submission.status != "no_response"):
        if current(sub, key) is None:  # e.g. embedded before the answer key listed its questions
            segment_submission(db, key, sub)
    runs = [cluster_assignment(db, coursework_id, key, model, dims, req.method, req.threshold, q["id"]) for q in qs]
    return {"questions": [_run_view(db, r) | {"question": label(q)} for r, q in zip(runs, qs)]}


def _run_view(db: Session, run: ClusterRun, question_id: str | None = None) -> dict:
    question_id = question_id or run.question_id
    ids = [m["submission_id"] for c in run.clusters for m in c["members"]] + [o["submission_id"] for o in run.outliers]
    subs = {s.id: s for s in db.query(Submission).filter(Submission.id.in_(ids))}
    if question_id:  # one question's marks
        grades = {g.submission_id: SimpleNamespace(score=sum(float(c["awarded"]) for c in g.breakdown),
                                                   grading_mode=g.grading_mode, approved=False)
                  for g in db.query(QuestionGrade).filter(QuestionGrade.submission_id.in_(ids),
                                                          QuestionGrade.question_id == question_id,
                                                          QuestionGrade.answer_key_id == run.answer_key_id)}
    else:
        grades = {g.submission_id: g for g in db.query(Grade).filter(Grade.submission_id.in_(ids))}

    def who(sid):
        s, g = subs.get(sid), grades.get(sid)
        return {"submission_id": sid, "student": s.student_name if s else "?",
                "score": g.score if g else None, "grading_mode": (g.grading_mode or "individual") if g else None,
                "approved": bool(g.approved) if g else False}

    return {
        "run_id": run.id, "method": run.method, "threshold": run.threshold,
        "embedding_model": run.embedding_model, "created_at": run.created_at.isoformat() if run.created_at else None,
        "clusters": [{"cluster_id": c["cluster_id"], "representative": who(c["medoid"]),
                      "members": [who(m["submission_id"]) | {"similarity": m["similarity"]} for m in c["members"]]}
                     for c in run.clusters],
        "outliers": [who(o["submission_id"]) | {"reason": o["reason"]} for o in run.outliers],
        "evaluation": evaluate(db, run) if not question_id else None,
    }


@router.get("/{coursework_id}")
def view(coursework_id: str, db: Session = Depends(get_db)):
    st = get_settings()
    out = {"mode": st.representative_grading, "usage": usage_summary(db, coursework_id)}
    if st.representative_grading == "off":
        return out | {"run": None}
    total = db.query(Submission).filter(Submission.coursework_id == coursework_id,
                                        Submission.status != "no_response").count()
    key = latest_key(db, coursework_id)
    out |= {"embedded": len(_embedded_ids(db, coursework_id)), "submissions": total}
    qs = questions_of(key) if key else []
    if qs:
        views = []
        for q in qs:
            run = latest_run(db, coursework_id, key, q["id"])
            views.append(_run_view(db, run, q["id"]) | {"question": label(q)} if run else {"question": label(q), "clusters": None})
        return out | {"run": None, "questions": views}
    run = latest_run(db, coursework_id, key)
    return out | {"run": _run_view(db, run) if run else None}


@router.get("/{coursework_id}/calibration")
def calibration(coursework_id: str, db: Session = Depends(get_db)):
    _enabled()
    model, dims = _space()
    return {"rows": calibrate(db, coursework_id, model, dims)}
