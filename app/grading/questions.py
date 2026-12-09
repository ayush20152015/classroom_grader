"""Assignments with several questions: the answer key seen one question at a time.

An answer key with no `questions` (or one) is graded as one question, exactly as before.
With several, each question is graded with only its own criteria, its own reference
material and the student's pages for it; the per-question marks are then combined.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


def questions_of(key) -> list[dict]:
    """The key's questions when there are at least two; [] means "one question"."""
    qs = list(getattr(key, "questions", None) or [])
    return qs if len(qs) >= 2 else []


def is_multi(key) -> bool:
    return bool(questions_of(key))


def label(q: dict) -> str:
    return (q.get("label") or q["id"]).strip()


@dataclass
class QuestionKey:
    """Duck-types AnswerKey for one question: the grader and the rubric checks work on it."""

    id: int
    question_id: str
    question: str
    reference_answer: str
    rubric: list[dict]
    total_marks: float
    min_marks: float = 0.0
    diagram_paths: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    label: str = ""


def question_key(key, question_id: str) -> QuestionKey:
    q = next((q for q in questions_of(key) if q["id"] == question_id), None)
    if q is None:
        raise KeyError(f"no question '{question_id}' in this answer key")
    rubric = [r for r in key.rubric if r.get("question_id") == question_id]
    crit_ids = {r["id"] for r in rubric}
    head = f"Question {label(q)}" + (f" (part of: {key.question.strip()})" if (key.question or "").strip() else "")
    return QuestionKey(
        id=key.id, question_id=question_id, question=f"{head}\n{q.get('text', '')}".strip(),
        reference_answer=q.get("reference_answer", ""), rubric=rubric,
        total_marks=sum(float(r["marks"]) for r in rubric), label=label(q),
        warnings=[w for w in (key.warnings or []) if any(r["criterion"] in w for r in rubric)] if crit_ids else [],
    )


# ---------- typed answers: split at the question labels ----------

def _marker(lbl: str) -> re.Pattern:
    """A line that starts with the label: "Q1", "Question 1", "1.", "1)", "(1)", "Ans 1:"."""
    core = re.escape(lbl.lstrip("Qq").strip() if re.fullmatch(r"[Qq]\s*\d+.*", lbl) else lbl)
    return re.compile(
        rf"^[ \t]*(?:\(|\[)?(?:q(?:uestion|n)?\.?|ans(?:wer)?\.?)?[ \t]*{core}(?:\)|\]|\.|:|-|\s)",
        re.IGNORECASE | re.MULTILINE)


def split_text(text: str, questions: list[dict]) -> tuple[dict[str, str], list[str]]:
    """({question_id: its part of the text}, ids whose part wasn't found). Questions not
    found get the whole text, so nothing a student wrote is ever hidden from the grader."""
    text = text or ""
    if not text.strip():
        return {q["id"]: "" for q in questions}, []
    starts = []
    for q in questions:
        m = _marker(label(q)).search(text)
        if m:
            starts.append((m.start(), q["id"]))
    starts.sort()
    found = {qid for _, qid in starts}
    out = {}
    for i, (pos, qid) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else len(text)
        out[qid] = text[pos:end].strip()
    if starts and starts[0][0] > 0 and text[:starts[0][0]].strip():
        lead = text[:starts[0][0]].strip()  # text before the first label: give it to the first question
        out[starts[0][1]] = lead + "\n" + out[starts[0][1]]
    missing = [q["id"] for q in questions if q["id"] not in found]
    for qid in missing:
        out[qid] = text
    return out, missing
