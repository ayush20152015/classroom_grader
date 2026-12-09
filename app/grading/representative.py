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

from sqlalchemy.orm import Session

from app.config import get_settings
from app.grading.grader import GradingError, _outcome, build_parts, grade
from app.grading.providers import Provider, get_provider
from app.grading.usage import Usage
from app.grading.usage import record as record_usage
from app.models import AnswerKey, ClusterRun, Grade, Submission
from app.schemas import CriterionResult, VerifyResult


def _rep_summary(key: AnswerKey, rep: Grade, rep_name: str) -> str:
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


def reuse_allowed(verdicts: list[dict], rep: Grade, sub: Submission) -> tuple[bool, str]:
    if rep.needs_review and not rep.approved:
        return False, "representative's grade is waiting for review"
    if sub.skipped_files:
        return False, "an attachment couldn't be read"
    other = [v["criterion_id"] for v in verdicts if v["verdict"] != "same"]
    if other:
        return False, "verification found differences or uncertainty in: " + ", ".join(other)
    return True, "every criterion verified the same as the representative"


def reused_outcome(key: AnswerKey, rep: Grade, rep_name: str, sub: Submission, verdicts: list[dict]):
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
    from app.grading.router import save_outcome

    mode = mode or get_settings().representative_grading
    provider = provider or get_provider()
    where = {"cluster_run_id": run.id, "cluster_id": cluster["cluster_id"],
             "representative_submission_id": cluster["medoid"]}
    rep_sub = db.get(Submission, cluster["medoid"])
    rep = db.query(Grade).filter_by(submission_id=rep_sub.id).one_or_none()
    if rep is None or rep.answer_key_id != key.id:
        rep = save_outcome(db, key, rep_sub, grade(key, rep_sub, provider), grading_mode="representative", **where)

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
        save_outcome(db, key, sub, grade(key, sub, provider), grading_mode="individual",
                     verification=verdicts, **where, **extra)
        done["individual"] += 1
    return done
