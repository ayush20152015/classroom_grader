"""Predicted grades: Claude grades a few students; the rest get a grade from the students
most like them.

1. Students are compared with the vectors the "similar answers" grouping already made
   (Gemini embeddings of the pages). Optionally, each sheet is also read as text (one
   cheap model call per student), so answers can be compared by what they say rather
   than how the page looks, with each question's final answer picked out.
2. Similarities are rescaled within the class (raw ones bunch up between 0.93 and 0.98).
3. Claude grades a budget of students: first ones covering different kinds of answer,
   then whichever prediction is most doubtful, one at a time.
4. Everyone else gets, per rubric criterion, the similarity-weighted average of the
   PREDICTION_K most similar graded students whose final answer matches theirs. So a
   predicted grade can be higher or lower than any one graded student's.
5. A prediction is doubtful when the closest graded students disagree, none is close, or
   none has the same final answer. Doubtful ones left when the budget is spent go to the
   teacher.
6. Benefit of the doubt: every prediction is rounded up by the largest under-prediction
   measured, never above full marks.

replay() runs all of this on an assignment Claude already graded student by student,
pretending only the budget was graded, and compares the predictions with the real grades.
It changes nothing.
"""

from __future__ import annotations

import hashlib
import re

import numpy as np
from sqlalchemy.orm import Session

from app.config import get_settings
from app.grading.questions import label, questions_of, split_text
from app.models import ClusterRun, Grade, QuestionGrade, Submission, SubmissionEmbedding
from app.submissions.files import MAX_SIDE, submission_pages

TRANSCRIPT_VERSION = "t1"
TRANSCRIPT_PAGE = -2  # SubmissionEmbedding.page_number of a transcript vector
MAX_PAGES = 15
WHOLE = "_"  # question id used for a one-question assignment


# ---------- 1. transcripts ----------

def transcript_hash(sub: Submission) -> str:
    h = hashlib.sha256(TRANSCRIPT_VERSION.encode())
    for p in [sub.text or ""] + list(sub.file_paths or []):
        h.update(p.encode())
        h.update(b"\x00")
    return h.hexdigest()


def has_transcript(sub: Submission) -> bool:
    t = sub.transcript or {}
    return t.get("hash") == transcript_hash(sub) and not t.get("error")


def transcriber():
    """The model that turns pages into text: the grading provider in the API modes, else
    Gemini (its key is set for embeddings in Claude-app mode)."""
    from app.grading.providers import GeminiProvider, get_provider

    name = get_settings().llm_provider.lower()
    return get_provider(name) if name in ("gemini", "claude") else GeminiProvider()


def _qids(key) -> list[str]:
    return [q["id"] for q in questions_of(key)] or [WHOLE]


def transcribe_submission(db: Session, key, sub: Submission, provider=None) -> dict:
    """Turn a submission into text (cached until its files change)."""
    from app.grading.prompts import render_questions
    from app.grading.usage import record as record_usage

    if has_transcript(sub):
        return sub.transcript
    qs = questions_of(key) or [{"id": WHOLE, "label": "the question", "text": key.question}]
    pages = [] if sub.status == "no_response" else submission_pages(sub.file_paths or [], max_side=MAX_SIDE, max_pages=MAX_PAGES)
    out = {"hash": transcript_hash(sub), "version": TRANSCRIPT_VERSION, "pages": {}, "page_q": {}, "final": {}, "model": ""}
    if pages:
        provider = provider or transcriber()
        student: list = []
        for n, _, jpeg, _, _ in pages:
            student += [{"text": f"[page {n}]"}, {"bytes": jpeg, "mime": "image/jpeg"}]
        result = provider.transcribe([{"text": render_questions(qs, key.rubric if questions_of(key) else [])}], student)
        known = {q["id"] for q in qs}
        for p in result.pages:
            out["pages"][str(p.page)] = p.text
            out["page_q"][str(p.page)] = [x for x in p.question_ids if x in known]
        out["final"] = {f.question_id: f.answer for f in result.final_answers if f.question_id in known}
        out["model"] = getattr(provider, "last_model", "")
        usage = getattr(provider, "last_usage", None)
        if usage is not None and getattr(usage, "calls", 0):
            record_usage(db, sub.coursework_id, "transcribe", usage, sub.id)
    sub.transcript = out
    db.commit()
    return out


def question_texts(key, sub: Submission) -> dict[str, str]:
    """{question id: what the student wrote for it} (typed answer + transcribed pages)."""
    t = sub.transcript or {}
    qs = questions_of(key)
    if not qs:
        pages = [t.get("pages", {})[n] for n in sorted(t.get("pages", {}), key=int)]
        return {WHOLE: "\n".join([sub.text or ""] + pages).strip()}
    typed, _ = split_text(sub.text or "", qs) if (sub.text or "").strip() else ({}, [])
    out = {}
    for q in qs:
        nums = [n for n, ids in t.get("page_q", {}).items() if q["id"] in ids]
        if not nums and t.get("pages"):
            nums = list(t["pages"])  # page not matched to any question: use every page
        out[q["id"]] = "\n".join([typed.get(q["id"], "")] + [t["pages"][n] for n in sorted(nums, key=int)]).strip()
    return out


def embed_transcript(db: Session, key, sub: Submission, embedder) -> None:
    """One text vector per question of the transcript (cached by content)."""
    from app.grading.embeddings import Item, _normalise

    space = dict(embedding_model=embedder.model, dims=embedder.dims, preprocessing_version=TRANSCRIPT_VERSION)
    old = {(r.info or {}).get("question_id"): r for r in db.query(SubmissionEmbedding).filter_by(
        submission_id=sub.id, source_type="transcript", **space)}
    for qid, text in question_texts(key, sub).items():
        h = hashlib.sha256(text.encode()).hexdigest()
        row = old.get(qid)
        if row is not None and row.content_hash == h:
            continue
        if not text.strip():
            if row is not None:
                db.delete(row)
            continue
        row = row or SubmissionEmbedding(submission_id=sub.id, coursework_id=sub.coursework_id,
                                         page_number=TRANSCRIPT_PAGE, modality="text", source_type="transcript",
                                         info={"question_id": qid}, **space)
        row.content_hash, row.vector = h, _normalise(embedder.embed(Item(text=text)))
        db.add(row)
    db.commit()


def transcript_vectors(db: Session, cw: str, qid: str) -> dict[str, list[float]]:
    st = get_settings()
    rows = db.query(SubmissionEmbedding).filter_by(coursework_id=cw, source_type="transcript",
                                                   embedding_model=st.embedding_model, dims=st.embedding_dims,
                                                   preprocessing_version=TRANSCRIPT_VERSION)
    return {r.submission_id: r.vector for r in rows if (r.info or {}).get("question_id") == qid}


def image_vectors(db: Session, cw: str, key, qid: str) -> dict[str, list[float]]:
    from app.grading.embeddings import question_vectors_of, submission_vectors

    st = get_settings()
    if qid == WHOLE:
        return submission_vectors(db, cw, st.embedding_model, st.embedding_dims)
    return question_vectors_of(db, cw, key, qid, st.embedding_model, st.embedding_dims)[0]


# ---------- 2. final answers ----------

_UNIT_POWER = re.compile(r"(\^\s*-?\d+|[⁰¹²³⁴⁵⁶⁷⁸⁹⁻]+)")


def norm_final(answer: str | None):
    """A final answer reduced to what must match: its numbers (unit powers dropped), else
    its words. None when there's nothing to compare."""
    a = (answer or "").lower().strip()
    if not a or "illegible" in a:
        return None
    a = _UNIT_POWER.sub("", a.replace(",", ""))
    nums = re.findall(r"-?\d+(?:\.\d+)?", a)
    if nums:
        return tuple(f"{float(x):.3g}" for x in nums)
    words = re.sub(r"[^a-z0-9]+", " ", a).strip()
    return words or None


# ---------- 3–5. predicting ----------

def rescale(s: np.ndarray) -> np.ndarray:
    """Spread similarities over 0..1 within the class: the 5th percentile of pairs → 0,
    the highest → 1. Raw cosine similarity of answers to one question bunches up."""
    n = len(s)
    if n < 3:
        return np.clip(s, 0, 1)
    vals = s[~np.eye(n, dtype=bool)]
    lo, hi = np.percentile(vals, 5), np.percentile(vals, 99.5)
    return np.clip((s - lo) / max(hi - lo, 1e-6), 0, 1)


class Predictor:
    """Predictions for one question from the students graded so far."""

    def __init__(self, ids: list[str], vectors: list[list[float]], finals: dict[str, str | None],
                 rubric: list[dict], k: int | None = None):
        v = np.asarray(vectors, dtype=float)
        v = v / np.maximum(np.linalg.norm(v, axis=1, keepdims=True), 1e-12)
        self.ids, self.raw = ids, v @ v.T
        self.r = rescale(self.raw)
        self.final = [norm_final(finals.get(i)) for i in ids]
        self.rubric = rubric
        self.max_marks = sum(float(c["marks"]) for c in rubric) or 1.0
        self.k = k or get_settings().prediction_k

    def predict(self, i: int, graded: dict[int, dict[str, float]]) -> dict:
        g = sorted(graded, key=lambda j: -self.raw[i, j])
        mine = self.final[i]
        same = [j for j in g if mine is not None and self.final[j] == mine]
        others_have = any(self.final[j] is not None for j in g)
        mismatch = mine is not None and not same and others_have
        nb = (same or g)[: self.k]
        w = self.r[i, nb] ** 2 + 1e-3
        crit = {c["id"]: float(np.dot(w, [graded[j].get(c["id"], 0.0) for j in nb]) / w.sum()) for c in self.rubric}
        total = min(max(sum(crit.values()), 0.0), self.max_marks)
        totals = [sum(graded[j].values()) for j in nb]
        spread = (max(totals) - min(totals)) / self.max_marks
        top = float(self.r[i, nb[0]])
        reasons = []
        if mismatch:
            reasons.append("final answer differs from every graded student's")
        if spread > 0.15:
            reasons.append(f"the closest graded students disagree ({min(totals):g}–{max(totals):g})")
        if top < 0.3:
            reasons.append("no graded student is close")
        return {"total": total, "criteria": crit, "neighbours": [(j, float(self.raw[i, j])) for j in nb],
                "uncertainty": spread + (1 - top) * 0.5 + (1.0 if mismatch else 0.0), "reasons": reasons}

    def seeds(self, n: int) -> list[int]:
        """The most typical answer, then the answer least like any chosen so far, and so on."""
        chosen = [int(np.argmax(self.raw.mean(axis=1)))]
        while len(chosen) < min(n, len(self.ids)):
            closest = self.raw[:, chosen].max(axis=1)
            closest[chosen] = np.inf
            chosen.append(int(np.argmin(closest)))
        return chosen

    def run(self, budget: int, grade) -> tuple[list[int], dict[int, dict]]:
        """Spend `budget` gradings (grade(i) -> {criterion id: marks}); returns the order
        students were graded in and the predictions for everyone else."""
        budget = max(1, min(budget, len(self.ids)))
        n_seed = max(1, round(budget * get_settings().prediction_seed_share))
        graded: dict[int, dict[str, float]] = {}
        order = []
        for i in self.seeds(n_seed):
            graded[i] = grade(i)
            order.append(i)
        while len(graded) < budget:
            preds = {i: self.predict(i, graded) for i in range(len(self.ids)) if i not in graded}
            i = max(preds, key=lambda x: preds[x]["uncertainty"])
            graded[i] = grade(i)
            order.append(i)
        return order, {i: self.predict(i, graded) for i in range(len(self.ids)) if i not in graded}


# ---------- replay on an assignment graded student by student ----------

def _rubric_for(key, qid: str) -> list[dict]:
    return [c for c in key.rubric if qid == WHOLE or c.get("question_id") == qid]


def true_marks(db: Session, key, qid: str, sub_ids: list[str]) -> dict[str, dict[str, float]]:
    """{submission id: {criterion id: marks}} from grades Claude gave one by one."""
    ids = {c["id"] for c in _rubric_for(key, qid)}
    out = {}
    if qid == WHOLE:
        rows = [(g.submission_id, g.breakdown) for g in db.query(Grade).filter(Grade.submission_id.in_(sub_ids))
                if g.grading_mode in (None, "individual", "representative")]
    else:
        rows = [(q.submission_id, q.breakdown) for q in db.query(QuestionGrade).filter(
            QuestionGrade.submission_id.in_(sub_ids), QuestionGrade.question_id == qid)
            if q.grading_mode in (None, "individual", "representative")]
    for sid, breakdown in rows:
        marks = {b["criterion_id"]: float(b.get("awarded", 0)) for b in breakdown or [] if b.get("criterion_id") in ids}
        if set(marks) == ids:
            out[sid] = marks
    return out


def _metrics(errors: list[float], flagged: list[bool], max_marks: float) -> dict:
    e = np.abs(np.asarray(errors, dtype=float))
    ok = e[~np.asarray(flagged, dtype=bool)] if len(e) else e
    r = lambda x: round(float(x), 2)  # noqa: E731
    return {
        "predicted": int(len(e)),
        "mean_error": r(e.mean()) if len(e) else None,
        "worst_error": r(e.max()) if len(e) else None,
        "within_1": int((e <= 1 + 1e-9).sum()),
        "within_2": int((e <= 2 + 1e-9).sum()),
        "within_10pct": int((e <= 0.1 * max_marks + 1e-9).sum()),
        "flagged": int(sum(flagged)),
        "mean_error_not_flagged": r(ok.mean()) if len(ok) else None,
        "worst_error_not_flagged": r(ok.max()) if len(ok) else None,
    }


def benefit_of_doubt(pairs: list[tuple[float, float, bool]], max_marks: float) -> dict:
    """Round every prediction up by the largest under-prediction seen, capped at full marks,
    so no predicted student gets less than their real grade. pairs: (predicted, real,
    flagged); flagged ones go to the teacher, so they don't count.

    The margin is measured on the same students it is applied to, so it is checked on
    students it didn't see too: each half's margin applied to the other half."""
    ok = [(p, t) for p, t, f in pairs if not f]
    r = lambda x: round(float(x), 2)  # noqa: E731

    def margin(xs):
        return max([0.0] + [t - p for p, t in xs])

    def under(xs, m):
        return sum(1 for p, t in xs if min(max_marks, p + m) < t - 1e-9)

    def short(xs, m):
        return max([0.0] + [t - min(max_marks, p + m) for p, t in xs])

    m = margin(ok)
    a, b = ok[::2], ok[1::2]
    return {
        "margin": r(m),
        "avg_extra_marks": r(np.mean([min(max_marks, p + m) - t for p, t in ok])) if ok else None,
        "most_extra_marks": r(max(min(max_marks, p + m) - t for p, t in ok)) if ok else None,
        "below_real_grade_on_unseen": under(b, margin(a)) + under(a, margin(b)),
        "most_below_on_unseen": r(max(short(b, margin(a)), short(a, margin(b)))),
        "of": len(ok),
    }


def _simulate(ids, vectors, finals, truth, rubric, budget):
    p = Predictor(ids, vectors, finals, rubric)
    order, preds = p.run(budget, lambda i: truth[ids[i]])
    errors = {ids[i]: pr["total"] - sum(truth[ids[i]].values()) for i, pr in preds.items()}
    return p, order, preds, errors


def formula_baseline(db: Session, key, cw: str, qid: str, truth: dict) -> dict | None:
    """The proposal it replaces: each group member gets representative's grade × similarity."""
    run = (db.query(ClusterRun).filter_by(coursework_id=cw, answer_key_id=key.id,
                                          question_id=None if qid == WHOLE else qid)
           .order_by(ClusterRun.id.desc()).first())
    if run is None:
        return None
    max_marks = sum(float(c["marks"]) for c in _rubric_for(key, qid)) or 1.0
    errors, graded = [], set()
    for c in run.clusters:
        graded.add(c["medoid"])
        if c["medoid"] not in truth:
            continue
        rep = sum(truth[c["medoid"]].values())
        for m in c["members"]:
            if m["submission_id"] != c["medoid"] and m["submission_id"] in truth:
                errors.append(rep * float(m["similarity"]) - sum(truth[m["submission_id"]].values()))
    graded |= {o["submission_id"] for o in run.outliers}
    if not errors:
        return None
    return {"claude_graded": len(graded), "groups": len(run.clusters)} | _metrics(errors, [False] * len(errors), max_marks)


def status(db: Session, cw: str) -> dict:
    key = _latest(db, cw)
    subs = [s for s in db.query(Submission).filter_by(coursework_id=cw) if s.status != "no_response"]
    return {"submissions": len(subs), "transcribed": sum(1 for s in subs if has_transcript(s)),
            "files_removed": sum(1 for s in subs if s.files_removed),
            "graded": len(true_marks(db, key, WHOLE, [s.id for s in subs])) if key and not questions_of(key) else None}


def _latest(db, cw):
    from app.answer_key.router import latest_key
    return latest_key(db, cw)


def replay(db: Session, cw: str, budget_pct: float = 25, rows: bool = True) -> dict:
    """Pretend only budget_pct% of the class was graded and predict the rest; compare with
    the real grades. Changes nothing."""
    key = _latest(db, cw)
    if key is None:
        raise ValueError("No answer key for this assignment")
    subs = {s.id: s for s in db.query(Submission).filter_by(coursework_id=cw) if s.status != "no_response"}
    out = {"budget_percent": f"{budget_pct:g}", "questions": []}
    per_student: dict[str, dict] = {}
    for qid in _qids(key):
        rubric = _rubric_for(key, qid)
        max_marks = sum(float(c["marks"]) for c in rubric)
        truth = true_marks(db, key, qid, list(subs))
        q = {"question": "the assignment" if qid == WHOLE else label(next(x for x in questions_of(key) if x["id"] == qid)),
             "max_marks": max_marks, "students_with_grades": len(truth), "methods": {}}
        q["methods"]["formula"] = formula_baseline(db, key, cw, qid, truth)
        finals = {sid: (s.transcript or {}).get("final", {}).get(qid) for sid, s in subs.items()}
        spaces = {"pages": image_vectors(db, cw, key, qid), "text": transcript_vectors(db, cw, qid)}
        # the per-student table: by the text when the sheets were read, else by the grouping's vectors
        shown = "text" if sum(1 for s in truth if s in spaces["text"]) >= 5 else "pages"
        q["students_by"] = shown
        for name, vecs in spaces.items():
            ids = [sid for sid in truth if sid in vecs]
            if len(ids) < 5:
                q["methods"][name] = None
                continue
            res = {}
            for pct in sorted({10, 15, 25, 35, budget_pct}):
                budget = max(1, round(len(ids) * pct / 100))
                p, order, preds, errors = _simulate(ids, [vecs[i] for i in ids],
                                                    finals if name == "text" else {}, truth, rubric, budget)
                pairs = [(preds[i]["total"], sum(truth[ids[i]].values()), bool(preds[i]["reasons"])) for i in preds]
                bod = benefit_of_doubt(pairs, max_marks)
                res[f"{pct:g}"] = {"claude_graded": len(order)} | _metrics(
                    list(errors.values()), [bool(preds[i]["reasons"]) for i in preds], max_marks) | {"rounded_up": bod}
                if name == shown and pct == budget_pct:
                    for i, pr in preds.items():
                        sid = ids[i]
                        r = per_student.setdefault(sid, {"student": subs[sid].student_name, "predicted": 0.0,
                                                         "actual": 0.0, "reasons": [], "graded_by_claude": False})
                        r["predicted"] += pr["total"]
                        r["given"] = r.get("given", 0.0) + min(max_marks, pr["total"] + bod["margin"])
                        r["actual"] += sum(truth[sid].values())
                        r["reasons"] += [f"{q['question']}: {x}" if qid != WHOLE else x for x in pr["reasons"]]
                        r.setdefault("like", []).extend(subs[ids[j]].student_name for j, _ in pr["neighbours"][:2])
                    for i in order:
                        sid = ids[i]
                        r = per_student.setdefault(sid, {"student": subs[sid].student_name, "predicted": 0.0,
                                                         "actual": 0.0, "reasons": [], "graded_by_claude": False})
                        r["predicted"] += sum(truth[sid].values())
                        r["given"] = r.get("given", 0.0) + sum(truth[sid].values())
                        r["actual"] += sum(truth[sid].values())
                        r["graded_by_claude"] = True
            q["methods"][name] = res
        out["questions"].append(q)
    if rows:
        table = [r | {"predicted": round(r["predicted"], 1), "actual": round(r["actual"], 1),
                      "given": round(r.get("given", r["predicted"]), 1), "given_minus_real": round(r.get("given", r["predicted"]) - r["actual"], 1),
                      "error": round(r["predicted"] - r["actual"], 1), "like": list(dict.fromkeys(r.get("like", [])))[:3]}
                 for r in per_student.values()]
        out["students"] = sorted(table, key=lambda r: (r["graded_by_claude"], -abs(r["error"])))
    out["transcribed"] = sum(1 for s in subs.values() if has_transcript(s))
    out["submissions"] = len(subs)
    return out
