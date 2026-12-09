"""Grading an assignment with several questions, one question at a time.

Each question is graded with its own criteria, its own reference pages (references.py)
and the student's pages for it (segmentation.py). The question grades are stored as
QuestionGrade rows; once every question has one for the current answer key they are
combined into the submission's Grade, checked against the whole rubric exactly like a
one-call grade.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.config import get_settings
from app.grading.grader import GradeOutcome, _outcome, _zero, grade
from app.grading.prompts import render_rubric
from app.grading.providers import GradingError
from app.grading.questions import QuestionKey, label, question_key, questions_of
from app.grading.references import reference_parts
from app.grading.segmentation import pages_for, segment_submission, text_for
from app.grading.usage import Usage
from app.grading.usage import record as record_usage
from app.models import AnswerKey, Grade, QuestionGrade, Submission
from app.schemas import CriterionResult


def student_parts(sub: Submission, seg: dict | None, qk: QuestionKey, all_pages: bool = False) -> tuple[list[dict], dict]:
    """The student's input for one question: their typed answer for it and their pages for
    it. all_pages (or no reliable split): every file, as in one-call grading."""
    from app.grading.embeddings import MAX_PAGES
    from app.submissions.files import MAX_SIDE, submission_pages

    chosen, why = (None, "every page asked for") if all_pages else pages_for(seg, qk.question_id)
    text = (sub.text or "") if all_pages else text_for(seg, qk.question_id, sub.text or "")
    out: list[dict] = [{"text": f"STUDENT SUBMISSION (question {qk.label})"}]
    if text.strip():
        out.append({"text": f"Typed answer:\n{text}"})
    info = {"pages": chosen, "why": why, "page_count": (seg or {}).get("page_count")}
    if chosen is None:
        for i, p in enumerate(sub.file_paths or [], 1):
            out += [{"text": f"[student file {i}]"}, {"file": p}]
    elif chosen:
        pages = {n: data for n, _, data, _, _ in submission_pages(sub.file_paths, max_side=MAX_SIDE, max_pages=MAX_PAGES)}
        for n in chosen:
            if n in pages:
                out += [{"text": f"[page {n}]"}, {"bytes": pages[n], "mime": "image/jpeg"}]
        out.append({"text": f"(Only the pages matched to question {qk.label} are shown: {len(chosen)} of "
                            f"{info['page_count']}. If the answer seems to continue elsewhere, say so in the reason "
                            "and set needs_review.)"})
    if sub.skipped_files:
        out.append({"text": "Attachments that could not be included: " + ", ".join(sub.skipped_files)})
    return out, info


def shared_parts(db: Session, key: AnswerKey, qk: QuestionKey, sub: Submission | None = None) -> tuple[list[dict], dict]:
    from app.grading.references import answer_query
    refs, info = reference_parts(db, key, qk.question_id, answer_query(db, key, sub, qk.question_id) if sub else None)
    return [{"text": render_rubric(qk.question, qk.reference_answer, qk.rubric, qk.total_marks)}] + refs, info


def grade_question(db: Session, key: AnswerKey, sub: Submission, question_id: str, provider=None,
                   seg: dict | None = None) -> tuple[GradeOutcome, dict]:
    """Grade one question of one submission with only what it needs. If the chosen pages
    turn out to hold nothing for the question, it is graded again with every page."""
    qk = question_key(key, question_id)
    shared, ref_info = shared_parts(db, key, qk, sub)
    student, info = student_parts(sub, seg, qk)
    o = grade(qk, sub, provider, parts=(shared, student))
    if info["pages"] and all(c["match"] == "not_attempted" for c in o.breakdown) and o.model:
        first = o.usage
        student, info2 = student_parts(sub, seg, qk, all_pages=True)
        o = grade(qk, sub, provider, parts=(shared, student))
        o.usage = first + o.usage
        info = info2 | {"retried_with_every_page": True}
    return o, info | {"reference": ref_info}


def save_question(db: Session, key: AnswerKey, sub: Submission, question_id: str, o: GradeOutcome,
                  **provenance) -> QuestionGrade:
    """Store one question's grade (replacing any earlier one) and record its tokens."""
    qg = (db.query(QuestionGrade).filter_by(submission_id=sub.id, question_id=question_id).one_or_none()
          or QuestionGrade(submission_id=sub.id, question_id=question_id))
    qg.answer_key_id = key.id
    qg.breakdown = o.breakdown
    qg.problems = [r for r in o.review_reasons if "skipped" in r or "invented" in r or "clamped" in r or "duplicate" in r]
    qg.model = o.model
    qg.usage = o.usage.as_dict() if o.usage.calls else None
    qg.grading_mode = provenance.pop("grading_mode", "individual")
    for k in ("cluster_run_id", "cluster_id", "representative_submission_id", "verification", "shadow", "pages", "feedback"):
        setattr(qg, k, provenance.pop(k, None))
    if provenance:
        raise TypeError(f"unknown provenance fields: {sorted(provenance)}")
    if o.usage.calls:
        record_usage(db, sub.coursework_id, "grade", o.usage, sub.id)
    db.add(qg)
    db.commit()
    return qg


def question_grades(db: Session, key: AnswerKey, sub_id: str) -> dict[str, QuestionGrade]:
    return {q.question_id: q for q in db.query(QuestionGrade).filter_by(submission_id=sub_id, answer_key_id=key.id)}


def assemble(db: Session, key: AnswerKey, sub: Submission) -> Grade | None:
    """Combine the question grades into the submission's Grade once all are there."""
    from app.grading.router import save_outcome

    qs = questions_of(key)
    have = question_grades(db, key, sub.id)
    if any(q["id"] not in have for q in qs):
        return None
    criteria = [CriterionResult(**c) for q in qs for c in have[q["id"]].breakdown]
    problems = [p for q in qs for p in (have[q["id"]].problems or [])]
    o = _outcome(key, criteria, problems, sub)
    o.model = ", ".join(dict.fromkeys(have[q["id"]].model for q in qs if have[q["id"]].model))
    modes = {have[q["id"]].grading_mode for q in qs}
    feedback = "\n".join(f"Q{label(q)}: {have[q['id']].feedback}" for q in qs if have[q["id"]].feedback)
    g = save_outcome(db, key, sub, o, grading_mode=modes.pop() if len(modes) == 1 else "mixed",
                     feedback=feedback or None)
    total = Usage()
    for q in qs:
        u = have[q["id"]].usage
        if u:
            total = total + Usage(**u)
    g.usage = total.as_dict() if total.calls else None
    g.parts = [{"question_id": q["id"], "label": label(q), "grading_mode": have[q["id"]].grading_mode,
                "score": sum(float(c["awarded"]) for c in have[q["id"]].breakdown),
                "representative_submission_id": have[q["id"]].representative_submission_id,
                "cluster_id": have[q["id"]].cluster_id, "verification": have[q["id"]].verification,
                "shadow": have[q["id"]].shadow, "pages": have[q["id"]].pages} for q in qs]
    db.commit()
    return g


def grade_submission(db: Session, key: AnswerKey, sub: Submission, provider=None, skip_clustered: bool = False) -> Grade | None:
    """Grade every question still missing for this answer key, then combine. skip_clustered:
    leave questions where this student is in a group of similar answers to that group's job."""
    from app.grading.clustering import cluster_of, latest_run
    from app.grading.providers import get_provider

    if sub.files_removed:
        from app.grading.grader import FILES_REMOVED
        raise GradingError(FILES_REMOVED)
    qs = questions_of(key)
    have = question_grades(db, key, sub.id)
    nothing = sub.status == "no_response" or (not (sub.text or "").strip() and not sub.file_paths)
    if nothing:
        for q in qs:
            if q["id"] not in have:
                qk = question_key(key, q["id"])
                save_question(db, key, sub, q["id"], grade(qk, sub, provider=None))
        return assemble(db, key, sub)
    provider = provider or get_provider()
    seg = segment_submission(db, key, sub, provider=provider if hasattr(provider, "segment") else None)
    for q in qs:
        if q["id"] in have:
            continue
        if skip_clustered and get_settings().representative_grading in ("shadow", "on") \
                and cluster_of(latest_run(db, sub.coursework_id, key, q["id"]), sub.id):
            continue
        o, info = grade_question(db, key, sub, q["id"], provider, seg)
        save_question(db, key, sub, q["id"], o, pages=info)
    return assemble(db, key, sub)


def zero_question(key: AnswerKey, question_id: str, reason: str) -> list[CriterionResult]:
    return _zero(question_key(key, question_id), reason)
