"""Predicted grades in the Claude-app flow: Claude grades 35% of the class (chosen by
grading_plan), everyone else gets a predicted grade rounded up in their favour."""

import math
import os
import tempfile

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/test.db")
os.environ.setdefault("WORKER_THREADS", "0")
os.environ.setdefault("STORAGE_DIR", tempfile.mkdtemp())

import numpy as np  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.grading import prediction  # noqa: E402
from app.grading.embeddings import PREPROCESSING_VERSION  # noqa: E402
from app.models import AnswerKey, ClusterRun, Grade, Job, Submission, SubmissionEmbedding  # noqa: E402

init_db()

CW = "pr-cw"
RUBRIC = [{"id": "pr-law", "criterion": "States F = ma", "marks": 5},
          {"id": "pr-calc", "criterion": "Computes a", "marks": 10},
          {"id": "pr-units", "criterion": "Units", "marks": 5}]
KINDS = {  # kind of answer: (share of class, marks per criterion)
    "right": (0.45, {"pr-law": 5, "pr-calc": 10, "pr-units": 3}),    # 18
    "perfect": (0.15, {"pr-law": 5, "pr-calc": 10, "pr-units": 5}),  # 20
    "wrong": (0.25, {"pr-law": 5, "pr-calc": 4, "pr-units": 5}),     # 14
    "weak": (0.15, {"pr-law": 2, "pr-calc": 5, "pr-units": 3}),      # 10
}
N = 60


def _class(db, embed=True):
    """A class whose answers fall into kinds the embeddings can tell apart. Returns the
    real marks Claude would give each student."""
    rng = np.random.default_rng(7)
    st = get_settings()
    ids = [s.id for s in db.query(Submission).filter_by(coursework_id=CW)]
    db.query(Grade).filter(Grade.submission_id.in_(ids)).delete(synchronize_session=False)
    for model in (Submission, SubmissionEmbedding, ClusterRun):
        db.query(model).filter_by(coursework_id=CW).delete()
    db.query(Job).filter(Job.ref == CW).delete()
    key = AnswerKey(course_id="pr-c", coursework_id=CW, question="2 kg, 8 N: a?", total_marks=20, rubric=RUBRIC)
    db.add(key)
    db.flush()
    centres = {k: rng.normal(size=8) for k in KINDS}
    real, i = {}, 0
    for kind, (share, marks) in KINDS.items():
        for _ in range(round(N * share)):
            sid = f"pr-s{i:02d}"
            db.add(Submission(id=sid, course_id="pr-c", coursework_id=CW, student_id=sid, student_name=f"{kind} {i}",
                              status="turned_in", text="", file_paths=[]))
            real[sid] = {c: max(0, m - int(rng.integers(0, 2))) if c == "pr-units" else m for c, m in marks.items()}
            if embed:
                v = centres[kind] + rng.normal(scale=0.25, size=8)
                db.add(SubmissionEmbedding(submission_id=sid, coursework_id=CW, page_number=-1, modality="image",
                                           content_hash="h", embedding_model=st.embedding_model, dims=st.embedding_dims,
                                           preprocessing_version=PREPROCESSING_VERSION, source_type="student_answer",
                                           vector=[float(x) for x in v / np.linalg.norm(v)]))
            i += 1
    db.add(Submission(id="pr-none", course_id="pr-c", coursework_id=CW, student_id="x", student_name="Absent",
                      status="no_response"))
    db.commit()
    return key, real


def _claude_grades(db, key, sid, marks):
    total = sum(marks.values())
    db.add(Grade(submission_id=sid, answer_key_id=key.id, score=total, max_marks=20, normalized=total,
                 grading_mode="individual", approved=True,
                 breakdown=[{"criterion_id": c, "awarded": a, "source": "rubric", "match": "partial", "evidence": "e",
                             "reason": "r", "needs_review": False} for c, a in marks.items()]))
    db.commit()


def _grade_until_done(db, key, real):
    graded, steps = [], 0
    while (r := prediction.plan(db, key, CW, None, 1, 10))["status"] != "done":
        steps += 1
        assert r["status"] == "grade" and 1 <= len(r["grade_next"]) <= 10
        for s in r["grade_next"]:
            assert s["submission_id"] not in graded
            _claude_grades(db, key, s["submission_id"], real[s["submission_id"]])
            graded.append(s["submission_id"])
    return r, graded, steps


def test_claude_grades_35_percent_and_the_rest_are_predicted_in_their_favour():
    db = SessionLocal()
    key, real = _class(db)
    assert prediction.enabled()
    r, graded, steps = _grade_until_done(db, key, real)
    assert len(graded) == math.ceil(N * 0.35) == r["budget"] == r["graded_by_claude"] == 21
    assert r["predicted"] == N - 21 and steps > 3  # seeds first, then doubtful ones a few at a time
    grades = {g.submission_id: g for g in db.query(Grade).filter(Grade.submission_id.in_(list(real) + ["pr-none"]))}
    predicted = [g for g in grades.values() if g.grading_mode == "predicted"]
    assert len(predicted) == N - 21 and "pr-none" not in grades
    marks = {c["id"]: c["marks"] for c in RUBRIC}
    below = 0
    for g in predicted:
        truth = sum(real[g.submission_id].values())
        assert g.score <= 20 and all(b["awarded"] <= marks[b["criterion_id"]] for b in g.breakdown)
        assert all(b["awarded"] * 2 == int(b["awarded"] * 2) for b in g.breakdown)  # half marks
        assert abs(g.score - truth) <= 3, (g.submission_id, g.score, truth)
        below += g.score < truth
        assert g.prediction["from"] and g.prediction["margin"] == r["rounded_up_by"]
        assert g.approved == (not g.needs_review)
    assert below <= 2  # rounded up: nearly everyone gets at least their real grade
    # calling again keeps everything as it is
    assert prediction.plan(db, key, CW, None, 1, 10)["status"] == "done"
    assert db.query(Grade).filter_by(submission_id=graded[0]).one().grading_mode == "individual"


def test_teacher_changed_prediction_counts_as_graded():
    db = SessionLocal()
    key, real = _class(db)
    _grade_until_done(db, key, real)
    g = db.query(Grade).filter(Grade.submission_id.in_(list(real)), Grade.grading_mode == "predicted").first()
    g.teacher_changed, g.score = True, 3
    db.commit()
    assert g.submission_id in prediction.true_marks(db, key, prediction.WHOLE, list(real))
    prediction.plan(db, key, CW, None, 1, 10)
    db.refresh(g)
    assert g.score == 3  # not overwritten


def test_waits_for_embeddings_then_hands_unreadable_ones_to_claude():
    db = SessionLocal()
    key, real = _class(db, embed=False)
    r = prediction.plan(db, key, CW, None, 1, 10)
    assert r["status"] == "preparing" and r["embedded"] == 0
    jobs = db.query(Job).filter_by(kind="embed", ref=CW).all()
    assert len(jobs) == N and "pr-none" not in {j.payload["submission_id"] for j in jobs}
    assert prediction.plan(db, key, CW, None, 1, 10)["status"] == "preparing"
    assert db.query(Job).filter_by(kind="embed", ref=CW).count() == N  # not queued twice
    for j in jobs:
        j.status = "failed"  # e.g. unreadable attachments
    db.commit()
    r = prediction.plan(db, key, CW, None, 1, 10)
    assert r["status"] == "grade" and "couldn't be compared" in r["why"] and len(r["grade_next"]) == 10


def test_rounding_up_is_capped_per_criterion():
    pr = {"criteria": {"pr-law": 4.9, "pr-calc": 7.2, "pr-units": 1.0}}
    up = prediction.rounded_up(pr, RUBRIC, 2.0)
    assert up["pr-law"] == 5 and up["pr-calc"] <= 10 and sum(up.values()) >= 4.9 + 7.2 + 1 + 2 - 1e-9
    assert prediction.rounded_up(pr, RUBRIC, 50) == {"pr-law": 5, "pr-calc": 10, "pr-units": 5}


def test_off_and_instructions(monkeypatch):
    from app.claude_app import mcp_server

    assert "grading_plan" in mcp_server._instructions() and "35%" in mcp_server._instructions()
    monkeypatch.setattr(get_settings(), "predicted_grading", "off")
    assert not prediction.enabled() and "predicts the rest" not in mcp_server._instructions()


def test_replay_on_a_class_graded_one_by_one():
    db = SessionLocal()
    key, real = _class(db)
    for sid, marks in real.items():
        _claude_grades(db, key, sid, marks)
    r = prediction.replay(db, CW)["questions"][0]
    assert r["claude_graded"] == 21 and r["predicted"] == N - 21 and r["mean_error"] < 1.5


def test_already_graded_past_the_budget_predicts_straight_away():
    db = SessionLocal()
    key, real = _class(db)
    # half the class was graded one by one before predicted grading (not the plan's picks)
    for sid in list(real)[::2]:
        _claude_grades(db, key, sid, real[sid])
    r = prediction.plan(db, key, CW, None, 1, 10)
    assert r["status"] == "done" and r["graded_by_claude"] == N // 2 and r["predicted"] == N - N // 2
