"""Predicted grades: Claude grades part of the class; the rest get a grade from the students
most like them (Claude-app grading, PREDICTED_GRADING=on).

1. Students are compared with the embeddings the "similar answers" grouping uses (Gemini
   embeddings of the pages; per question on assignments with several questions).
   Similarities are rescaled within the class: raw ones bunch up between 0.93 and 0.98.
2. Claude grades PREDICTION_BUDGET_PCT of the class (35%): first students covering
   different kinds of answer, then whichever prediction is most doubtful, a few at a time.
   Students that couldn't be embedded are always graded by Claude.
3. Everyone else gets, per rubric criterion, the similarity-weighted average of the
   PREDICTION_K most similar students Claude graded, so a grade can be higher or lower
   than any one graded student's.
4. Benefit of the doubt: each prediction is rounded up by the largest under-prediction
   measured on the students Claude graded (each predicted from the others), and to the
   next half mark, never above a criterion's marks.
5. Doubtful predictions (the closest graded students disagree, or none is close) wait for
   the teacher; the others are approved like a clean grade from Claude.

replay() runs steps 1–4 on an assignment Claude graded student by student and compares the
predictions with the real grades (for checking the method; not exposed in the app).
"""

from __future__ import annotations

import math

import numpy as np
from sqlalchemy.orm import Session

from app.config import get_settings
from app.grading.questions import label, question_key, questions_of
from app.models import ClusterRun, Grade, Job, QuestionGrade, Submission
from app.schemas import CriterionResult

WHOLE = "_"  # question id used for a one-question assignment
TRUTH_MODES = (None, "individual", "representative")
MAX_ACTIVE_BATCH = 5  # doubtful students handed out at a time (re-chosen after each batch)


def enabled() -> bool:
    st = get_settings()
    return st.predicted_grading == "on" and st.representative_grading != "on"


def _qids(key) -> list[str]:
    return [q["id"] for q in questions_of(key)] or [WHOLE]


def _rubric_for(key, qid: str) -> list[dict]:
    return [c for c in key.rubric if qid == WHOLE or c.get("question_id") == qid]


def vectors(db: Session, cw: str, key, qid: str) -> dict[str, list[float]]:
    from app.grading.embeddings import question_vectors_of, submission_vectors

    st = get_settings()
    if qid == WHOLE:
        return submission_vectors(db, cw, st.embedding_model, st.embedding_dims)
    return question_vectors_of(db, cw, key, qid, st.embedding_model, st.embedding_dims)[0]


# ---------- predicting ----------

def rescale(s: np.ndarray) -> np.ndarray:
    """Spread similarities over 0..1 within the class: the 5th percentile of pairs → 0,
    the highest → 1."""
    n = len(s)
    if n < 3:
        return np.clip(s, 0, 1)
    vals = s[~np.eye(n, dtype=bool)]
    lo, hi = np.percentile(vals, 5), np.percentile(vals, 99.5)
    return np.clip((s - lo) / max(hi - lo, 1e-6), 0, 1)


class Predictor:
    """Predictions for one question from the students graded so far."""

    def __init__(self, ids: list[str], vecs: list[list[float]], rubric: list[dict], k: int | None = None):
        v = np.asarray(vecs, dtype=float)
        v = v / np.maximum(np.linalg.norm(v, axis=1, keepdims=True), 1e-12)
        self.ids, self.raw = ids, v @ v.T
        self.r = rescale(self.raw)
        self.rubric = rubric
        self.max_marks = sum(float(c["marks"]) for c in rubric) or 1.0
        self.k = k or get_settings().prediction_k

    def predict(self, i: int, graded: dict[int, dict[str, float]]) -> dict:
        nb = sorted((j for j in graded if j != i), key=lambda j: -self.raw[i, j])[: self.k]
        w = self.r[i, nb] ** 2 + 1e-3
        crit = {c["id"]: float(np.dot(w, [graded[j].get(c["id"], 0.0) for j in nb]) / w.sum()) for c in self.rubric}
        totals = [sum(graded[j].values()) for j in nb]
        spread = (max(totals) - min(totals)) / self.max_marks
        top = float(self.r[i, nb[0]])
        reasons = []
        if spread > 0.15:
            reasons.append(f"the most similar graded answers got different marks ({min(totals):g}–{max(totals):g})")
        if top < 0.3:
            reasons.append("no graded answer is very similar")
        return {"total": min(sum(crit.values()), self.max_marks), "criteria": crit,
                "neighbours": [(j, float(self.raw[i, j])) for j in nb],
                "uncertainty": spread + (1 - top) * 0.5, "reasons": reasons}

    def seeds(self, n: int) -> list[int]:
        """The most typical answer, then the answer least like any chosen so far, and so on."""
        chosen = [int(np.argmax(self.raw.mean(axis=1)))]
        while len(chosen) < min(n, len(self.ids)):
            closest = self.raw[:, chosen].max(axis=1)
            closest[chosen] = np.inf
            chosen.append(int(np.argmin(closest)))
        return chosen

    def most_doubtful(self, graded: dict[int, dict], n: int) -> list[int]:
        preds = {i: self.predict(i, graded) for i in range(len(self.ids)) if i not in graded}
        return sorted(preds, key=lambda i: -preds[i]["uncertainty"])[:n]

    def margin(self, graded: dict[int, dict[str, float]]) -> float:
        """Largest under-prediction among the graded students, each predicted from the others."""
        under = []
        for i in graded:
            if len(graded) < 2:
                break
            pr = self.predict(i, graded)
            if not pr["reasons"]:
                under.append(sum(graded[i].values()) - pr["total"])
        return max([0.0] + under)

    def run(self, budget: int, grade) -> tuple[list[int], dict[int, dict]]:
        """Spend `budget` gradings (grade(i) -> {criterion id: marks}), as the live plan does."""
        budget = max(1, min(budget, len(self.ids)))
        graded: dict[int, dict[str, float]] = {}
        order = []
        for i in self.seeds(max(1, round(budget * get_settings().prediction_seed_share))):
            graded[i] = grade(i)
            order.append(i)
        while len(graded) < budget:
            for i in self.most_doubtful(graded, min(MAX_ACTIVE_BATCH, budget - len(graded))):
                graded[i] = grade(i)
                order.append(i)
        return order, {i: self.predict(i, graded) for i in range(len(self.ids)) if i not in graded}


def _ceil_half(x: float) -> float:
    return math.ceil(x * 2 - 1e-9) / 2


def rounded_up(pr: dict, rubric: list[dict], margin: float) -> dict[str, float]:
    """Add the margin across the criteria (in proportion to the marks still available) and
    round up to the half mark, never above a criterion's marks."""
    crit = pr["criteria"]
    room = {c["id"]: max(0.0, float(c["marks"]) - crit[c["id"]]) for c in rubric}
    total_room = sum(room.values())
    return {c["id"]: min(float(c["marks"]), _ceil_half(crit[c["id"]] + (margin * room[c["id"]] / total_room if total_room else 0)))
            for c in rubric}


# ---------- grades ----------

def true_marks(db: Session, key, qid: str, sub_ids: list[str]) -> dict[str, dict[str, float]]:
    """{submission id: {criterion id: marks}} for students Claude (or the teacher) graded."""
    ids = {c["id"] for c in _rubric_for(key, qid)}
    if qid == WHOLE:
        rows = [(g.submission_id, g.breakdown) for g in db.query(Grade).filter(Grade.submission_id.in_(sub_ids))
                if g.answer_key_id == key.id and (g.grading_mode in TRUTH_MODES or g.teacher_changed)]
    else:
        rows = [(q.submission_id, q.breakdown) for q in db.query(QuestionGrade).filter(
            QuestionGrade.submission_id.in_(sub_ids), QuestionGrade.question_id == qid,
            QuestionGrade.answer_key_id == key.id) if q.grading_mode in TRUTH_MODES]
    out = {}
    for sid, breakdown in rows:
        marks = {b["criterion_id"]: float(b.get("awarded", 0)) for b in breakdown or [] if b.get("criterion_id") in ids}
        if set(marks) == ids:
            out[sid] = marks
    return out


def save_prediction(db: Session, key, sub: Submission, qid: str, pr: dict, margin: float, names: dict[str, str],
                    ids: list[str]):
    from app.grading.grader import _outcome
    from app.grading.per_question import assemble, save_question
    from app.grading.router import save_outcome

    rubric = _rubric_for(key, qid)
    marks = rounded_up(pr, rubric, margin)
    like = [names.get(ids[j], "?") for j, _ in pr["neighbours"]]
    why = f"Predicted from the most similar graded answers ({', '.join(like)}), rounded up by up to {margin:g} marks"
    criteria = []
    for n, c in enumerate(rubric):
        m, full = marks[c["id"]], float(c["marks"])
        doubtful = bool(pr["reasons"]) and n == 0
        criteria.append(CriterionResult(
            criterion_id=c["id"], awarded=m, source="rubric",
            match="equivalent" if m >= full else "different" if m == 0 else "partial", evidence="",
            reason=f"Predicted grade, check it: {'; '.join(pr['reasons'])}" if doubtful else why, needs_review=doubtful))
    target = key if qid == WHOLE else question_key(key, qid)
    o = _outcome(target, criteria, [], sub)
    o.model = "predicted"
    info = {"from": [{"submission_id": ids[j], "student": names.get(ids[j], "?"), "similarity": round(s, 4)}
                     for j, s in pr["neighbours"]],
            "margin": margin, "predicted": round(pr["total"], 2), "doubtful": pr["reasons"]}
    nearest = ids[pr["neighbours"][0][0]]
    if qid == WHOLE:
        g = save_outcome(db, key, sub, o, grading_mode="predicted", representative_submission_id=nearest, feedback="")
        g.prediction = info
        db.commit()
        return g
    qg = save_question(db, key, sub, qid, o, grading_mode="predicted", representative_submission_id=nearest)
    qg.prediction = info
    db.commit()
    return assemble(db, key, sub)


# ---------- the live plan (grading_plan in the Claude app) ----------

def plan(db: Session, key, cw: str, qid: str | None, user_id: int, batch: int) -> dict:
    """What Claude should do next: wait for embeddings, grade these students, or (budget
    spent) everyone else has been given a predicted grade."""
    from app import workqueue

    qid = qid or WHOLE
    if qid != WHOLE and qid not in _qids(key):
        raise ValueError(f"Unknown question id '{qid}'")
    if qid == WHOLE and questions_of(key):
        raise ValueError("This assignment has several questions: call grading_plan with question_id, one question at a time")
    st = get_settings()
    subs = [s for s in db.query(Submission).filter_by(coursework_id=cw).order_by(Submission.student_name)
            if s.status != "no_response" and not s.files_removed]
    names = {s.id: s.student_name for s in subs}
    budget = max(1, math.ceil(len(subs) * st.prediction_budget_pct / 100))
    vecs = vectors(db, cw, key, qid)
    truth = true_marks(db, key, qid, list(names))
    head = {"class_size": len(subs), "budget": budget, "graded_by_claude": len(truth)}
    who = lambda sids: [{"submission_id": s, "student": names[s]} for s in sids]  # noqa: E731

    # 1. embeddings for everyone (queued here; the server makes them)
    missing = [s.id for s in subs if s.id not in vecs]
    if missing:
        jobs = db.query(Job).filter(Job.kind == "embed", Job.ref == cw).all()
        active = {j.payload.get("submission_id") for j in jobs if j.status in workqueue.ACTIVE}
        tried = {j.payload.get("submission_id") for j in jobs if j.status in ("done", "failed")}
        todo = [s for s in missing if s not in active and s not in tried]
        for s in todo:
            db.add(Job(kind="embed", ref=cw, label=names[s], user_id=user_id, payload={"submission_id": s}))
        if todo:
            db.commit()
            workqueue.notify()
        if todo or active & set(missing):
            return head | {"status": "preparing", "embedded": len(subs) - len(missing),
                           "next": "The server is comparing the students' answers. Tell the teacher, wait about a "
                                   "minute, then call grading_plan again."}
    # 2. students that can't be compared: Claude grades them
    cannot = [s for s in missing if s not in truth]
    if cannot:
        return head | {"status": "grade", "grade_next": who(cannot[:batch]),
                       "why": "these answers couldn't be compared with the others"}
    ids = [s.id for s in subs if s.id in vecs]
    ungraded = [s for s in ids if s not in truth]
    if not ungraded:
        return head | {"status": "done", "predicted": 0, "note": "Everyone is graded."}
    if len(ids) < 5:
        return head | {"status": "grade", "grade_next": who(ungraded[:batch]), "why": "the class is too small to predict"}
    p = Predictor(ids, [vecs[s] for s in ids], _rubric_for(key, qid))
    idx = {s: i for i, s in enumerate(ids)}
    # 3. students covering different kinds of answer (only while the budget isn't spent:
    #    students graded before, e.g. before predicted grading, count towards it)
    seeds = [ids[i] for i in p.seeds(max(1, round(budget * st.prediction_seed_share))) if ids[i] not in truth]
    if seeds and len(truth) < budget:
        return head | {"status": "grade", "grade_next": who(seeds[:batch]),
                       "why": "students with different kinds of answer"}
    graded = {idx[s]: m for s, m in truth.items() if s in idx}
    # 4. then the most doubtful predictions, a few at a time
    if len(truth) < budget:
        nxt = [ids[i] for i in p.most_doubtful(graded, min(MAX_ACTIVE_BATCH, batch, budget - len(truth)))]
        return head | {"status": "grade", "grade_next": who(nxt),
                       "why": "the students whose predicted grade is least certain"}
    # 5. budget spent: predict everyone else
    margin = p.margin(graded)
    review = []
    for s in ungraded:
        pr = p.predict(idx[s], graded)
        save_prediction(db, key, db.get(Submission, s), qid, pr, margin, names, ids)
        if pr["reasons"]:
            review.append({"student": names[s], "why": "; ".join(pr["reasons"])})
    return head | {"status": "done", "predicted": len(ungraded), "rounded_up_by": margin,
                   "needs_teacher": review,
                   "next": "Tell the teacher: how many you graded, how many got a predicted grade (rounded up by "
                           "rounded_up_by marks at most, never above full marks), and who needs checking."}


# ---------- replay (checking the method on a class graded one by one) ----------

def benefit_of_doubt(pairs: list[tuple[float, float, bool]], max_marks: float) -> dict:
    """pairs (predicted, real, doubtful): the margin that keeps every non-doubtful one at
    or above their real grade, and that margin checked on the other half of the class."""
    ok = [(p, t) for p, t, f in pairs if not f]

    def margin(xs):
        return max([0.0] + [t - p for p, t in xs])

    def short(xs, m):
        return max([0.0] + [t - min(max_marks, p + m) for p, t in xs])

    m, a, b = margin(ok), ok[::2], ok[1::2]
    return {"margin": round(m, 2),
            "avg_extra_marks": round(float(np.mean([min(max_marks, p + m) - t for p, t in ok])), 2) if ok else None,
            "most_below_on_unseen": round(max(short(b, margin(a)), short(a, margin(b))), 2), "of": len(ok)}


def formula_baseline(db: Session, key, cw: str, qid: str, truth: dict) -> dict | None:
    """Each group member gets the representative's grade × similarity (for comparison)."""
    run = (db.query(ClusterRun).filter_by(coursework_id=cw, answer_key_id=key.id,
                                          question_id=None if qid == WHOLE else qid)
           .order_by(ClusterRun.id.desc()).first())
    if run is None:
        return None
    errors = [sum(truth[c["medoid"]].values()) * float(m["similarity"]) - sum(truth[m["submission_id"]].values())
              for c in run.clusters if c["medoid"] in truth
              for m in c["members"] if m["submission_id"] != c["medoid"] and m["submission_id"] in truth]
    if not errors:
        return None
    e = np.abs(errors)
    return {"predicted": len(e), "mean_error": round(float(e.mean()), 2), "worst_error": round(float(e.max()), 2)}


def replay(db: Session, cw: str, budget_pct: float | None = None) -> dict:
    from app.answer_key.router import latest_key

    key = latest_key(db, cw)
    budget_pct = budget_pct or get_settings().prediction_budget_pct
    subs = [s.id for s in db.query(Submission).filter_by(coursework_id=cw) if s.status != "no_response"]
    out = []
    for qid in _qids(key):
        rubric, truth, vecs = _rubric_for(key, qid), true_marks(db, key, qid, subs), vectors(db, cw, key, qid)
        ids = [s for s in truth if s in vecs]
        max_marks = sum(float(c["marks"]) for c in rubric)
        q = {"question": qid if qid == WHOLE else label(next(x for x in questions_of(key) if x["id"] == qid)),
             "max_marks": max_marks, "formula": formula_baseline(db, key, cw, qid, truth)}
        if len(ids) >= 5:
            p = Predictor(ids, [vecs[s] for s in ids], rubric)
            order, preds = p.run(max(1, math.ceil(len(ids) * budget_pct / 100)), lambda i: truth[ids[i]])
            e = np.abs([pr["total"] - sum(truth[ids[i]].values()) for i, pr in preds.items()])
            q |= {"claude_graded": len(order), "predicted": len(preds), "mean_error": round(float(e.mean()), 2),
                  "worst_error": round(float(e.max()), 2),
                  "rounded_up": benefit_of_doubt([(pr["total"], sum(truth[ids[i]].values()), bool(pr["reasons"]))
                                                  for i, pr in preds.items()], max_marks)}
        out.append(q)
    return {"budget_percent": budget_pct, "questions": out}
