"""Representative grading with per-member verification (API modes: gemini / claude).

For one cluster:
1. Grade the representative (the medoid, a real submission) in full, as usual.
2. For every other member, run a lighter verification call: rubric + the
   representative's per-criterion marks and evidence + this member's pages (no reference
   files, low effort, optionally a smaller model).
3. REPRESENTATIVE_GRADING=on: reuse the representative's marks only when every criterion
   is verified "same", the representative's own grade isn't flagged, and nothing in the
   member's submission was unreadable. Otherwise grade the member in full.
   REPRESENTATIVE_GRADING=shadow: always grade the member in full; record what reuse
   would have given, to measure the false-equivalence rate before turning it on.
Every grade records how it was made (grading_mode, cluster, representative, verdicts).
"""

from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy.orm import Session

from app.config import get_settings
from app.grading.grader import GradingError, _outcome, build_parts, grade
from app.grading.providers import Provider, get_provider
from app.grading.usage import Usage
from app.grading.usage import record as record_usage
from app.models import AnswerKey, ClusterRun, Grade, QuestionGrade, Submission
from app.schemas import CriterionResult, VerifyResult


def _rep_summary(key, rep, rep_name: str) -> str:
    marks = {r["id"]: r["marks"] for r in key.rubric}
    lines = [f"REPRESENTATIVE ANSWER (already graded in detail; student: {rep_name}):"]
    for c in rep.breakdown:
        lines.append(f"- {c['criterion_id']}: {c['awarded']:g}/{marks.get(c['criterion_id'], 0):g} "
                     f"({c['match']}). Evidence: {c['evidence'] or '(none)'}. Reason: {c['reason'] or ''}")
    return "\n".join(lines)


def verification_parts(key: AnswerKey, rep: Grade, rep_name: str, sub: Submission):
    from app.grading.prompts import render_rubric

    shared = [{"text": render_rubric(key.question, key.reference_answer, key.rubric, key.total_marks)},
              {"text": _rep_summary(key, rep, rep_name)}]
    _, student = build_parts(key, sub)
    return shared, student


def verdicts_for(key: AnswerKey, result: VerifyResult) -> list[dict]:
    """One verdict per rubric criterion; anything missing or invented counts as unsure."""
    got = {v.criterion_id: v for v in result.criteria}
    return [{"criterion_id": r["id"], "verdict": got[r["id"]].verdict if r["id"] in got else "unsure",
             "note": got[r["id"]].note if r["id"] in got else "no verdict returned"} for r in key.rubric]


def _flagged(rep) -> bool:
    if isinstance(rep, QuestionGrade):  # one question's marks: flagged if any criterion is
        return bool(rep.problems) or any(c.get("needs_review") for c in rep.breakdown)
    return bool(rep.needs_review and not rep.approved)


def reuse_allowed(verdicts: list[dict], rep, sub: Submission) -> tuple[bool, str]:
    if _flagged(rep):
        return False, "representative's grade is waiting for review"
    if sub.skipped_files:
        return False, "an attachment couldn't be read"
    other = [v["criterion_id"] for v in verdicts if v["verdict"] != "same"]
    if other:
        return False, "verification found differences or uncertainty in: " + ", ".join(other)
    return True, "every criterion verified the same as the representative"


def reused_outcome(key, rep, rep_name: str, sub: Submission, verdicts: list[dict]):
    notes = {v["criterion_id"]: v["note"] for v in verdicts}
    criteria = [CriterionResult(**(c | {
        "evidence": f"Same as the representative ({rep_name}): {notes.get(c['criterion_id'], '')}".strip(),
        "needs_review": False,
    })) for c in rep.breakdown]
    out = _outcome(key, criteria, [], sub)
    out.model = rep.model or ""
    return out


def grade_cluster(db: Session, key: AnswerKey, run: ClusterRun, cluster: dict,
                  provider: Provider | None = None, mode: str | None = None) -> dict:
    """Grade one cluster. Idempotent: members already graded with this answer key are
    skipped, so a retried job carries on where it stopped."""
    from app.grading.references import grading_parts
    from app.grading.router import save_outcome

    mode = mode or get_settings().representative_grading
    provider = provider or get_provider()
    if run.question_id:
        return _grade_question_cluster(db, key, run, cluster, provider, mode)
    where = {"cluster_run_id": run.id, "cluster_id": cluster["cluster_id"],
             "representative_submission_id": cluster["medoid"]}
    rep_sub = db.get(Submission, cluster["medoid"])
    rep = db.query(Grade).filter_by(submission_id=rep_sub.id).one_or_none()
    if rep is None or rep.answer_key_id != key.id:
        rep = save_outcome(db, key, rep_sub, grade(key, rep_sub, provider, parts=grading_parts(db, key, rep_sub)), grading_mode="representative", **where)

    done = {"reused": 0, "individual": 0, "skipped": 0}
    for m in cluster["members"]:
        sid = m["submission_id"]
        if sid == rep_sub.id:
            continue
        sub = db.get(Submission, sid)
        existing = db.query(Grade).filter_by(submission_id=sid).one_or_none()
        if sub is None or (existing is not None and existing.answer_key_id == key.id):
            done["skipped"] += 1
            continue
        shared, student = verification_parts(key, rep, rep_sub.student_name, sub)
        try:
            result = provider.verify(shared, student)
            verdicts = verdicts_for(key, result)
        except GradingError as e:
            verdicts = [{"criterion_id": r["id"], "verdict": "unsure", "note": f"verification failed: {e}"} for r in key.rubric]
        finally:
            used = getattr(provider, "last_usage", Usage())
            if used.calls:
                record_usage(db, sub.coursework_id, "verify", used, sid)
        ok, why = reuse_allowed(verdicts, rep, sub)
        if mode == "on" and ok:
            save_outcome(db, key, sub, reused_outcome(key, rep, rep_sub.student_name, sub, verdicts),
                         grading_mode="verified_reuse", verification=verdicts, **where)
            done["reused"] += 1
            continue
        shadow = {"would_reuse": ok, "proposed_score": rep.score, "why": why} if mode == "shadow" else None
        extra = {"shadow": shadow} if shadow is not None else {}
        save_outcome(db, key, sub, grade(key, sub, provider, parts=grading_parts(db, key, sub)), grading_mode="individual",
                     verification=verdicts, **where, **extra)
        done["individual"] += 1
    return done


def _grade_question_cluster(db: Session, key: AnswerKey, run: ClusterRun, cluster: dict, provider, mode: str) -> dict:
    """One question's group: as grade_cluster, on that question's marks only. Each
    student's Grade is (re)combined once all their questions are graded."""
    from app.grading.per_question import (assemble, grade_question, save_question, shared_parts,
                                          student_parts)
    from app.grading.questions import question_key
    from app.grading.segmentation import segment_submission

    qid = run.question_id
    qk = question_key(key, qid)
    where = {"cluster_run_id": run.id, "cluster_id": cluster["cluster_id"],
             "representative_submission_id": cluster["medoid"]}

    def existing(sid):
        return db.query(QuestionGrade).filter_by(submission_id=sid, question_id=qid, answer_key_id=key.id).one_or_none()

    seg_of = lambda s: segment_submission(db, key, s, provider=provider if hasattr(provider, "segment") else None)  # noqa: E731
    rep_sub = db.get(Submission, cluster["medoid"])
    rep = existing(rep_sub.id)
    if rep is None:
        o, info = grade_question(db, key, rep_sub, qid, provider, seg_of(rep_sub))
        rep = save_question(db, key, rep_sub, qid, o, grading_mode="representative", pages=info, **where)
        assemble(db, key, rep_sub)
    rep_view = SimpleNamespace(breakdown=rep.breakdown, model=rep.model)

    done = {"reused": 0, "individual": 0, "skipped": 0}
    for m in cluster["members"]:
        sid = m["submission_id"]
        sub = db.get(Submission, sid)
        if sid == rep_sub.id:
            continue
        if sub is None or existing(sid) is not None:
            done["skipped"] += 1
            continue
        seg = seg_of(sub)
        shared, _ = shared_parts(db, key, qk)
        shared = shared[:1] + [{"text": _rep_summary(qk, rep_view, rep_sub.student_name)}]  # no reference pages
        student, info = student_parts(sub, seg, qk)
        try:
            verdicts = verdicts_for(qk, provider.verify(shared, student))
        except GradingError as e:
            verdicts = [{"criterion_id": r["id"], "verdict": "unsure", "note": f"verification failed: {e}"} for r in qk.rubric]
        finally:
            used = getattr(provider, "last_usage", Usage())
            if used.calls:
                record_usage(db, sub.coursework_id, "verify", used, sid)
        ok, why = reuse_allowed(verdicts, rep, sub)
        if mode == "on" and ok:
            o = reused_outcome(qk, rep_view, rep_sub.student_name, sub, verdicts)
            o.model = rep.model or ""
            save_question(db, key, sub, qid, o, grading_mode="verified_reuse", verification=verdicts,
                          pages=info, feedback=rep.feedback, **where)
            done["reused"] += 1
        else:
            proposed = sum(float(c["awarded"]) for c in rep.breakdown)
            shadow = {"would_reuse": ok, "proposed_score": proposed, "why": why} if mode == "shadow" else None
            o, info = grade_question(db, key, sub, qid, provider, seg)
            save_question(db, key, sub, qid, o, grading_mode="individual", verification=verdicts,
                          shadow=shadow, pages=info, **where)
            done["individual"] += 1
        assemble(db, key, sub)
    return done
