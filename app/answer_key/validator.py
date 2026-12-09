"""Service II: rubric checks at upload time.

The teacher's rubric is binding, so problems go back to the teacher:
  errors   → block grading (422)
  warnings → allowed, but shown up front (model will interpret these items)
"""

from app.schemas import Question, RubricItem

VAGUE_WORDS = {"well", "good", "properly", "correctly", "appropriately", "clearly", "nicely"}
EPS = 1e-6


def validate(rubric: list[RubricItem], total: float, questions: list[Question] | None = None) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    errors += _check_questions(rubric, questions or [])

    if not rubric:
        errors.append("Rubric has no criteria")
        return errors, warnings

    ids = [i.id for i in rubric]
    if len(set(ids)) != len(ids):
        errors.append("Rubric criterion ids must be unique")

    s = sum(i.marks for i in rubric)
    if abs(s - total) > EPS:
        errors.append(f"Marks sum to {s:g}, total is {total:g}")

    for i in rubric:
        if not i.criterion.strip():
            errors.append(f"Criterion '{i.id}' has no description")
            continue
        if i.breakdown is not None and abs(sum(i.breakdown.values()) - i.marks) > EPS:
            errors.append(
                f"'{i.id}' breakdown sums to {sum(i.breakdown.values()):g}, criterion is worth {i.marks:g}"
            )
        words = i.criterion.lower().split()
        too_short = len(words) < 4
        vague = any(w.strip(".,") in VAGUE_WORDS for w in words)
        big_without_split = i.marks > 3 and not i.breakdown
        if too_short or vague or big_without_split:
            warnings.append(f"'{i.criterion}' ({i.marks:g} marks) is vague: the model will interpret it")

    return errors, warnings


def _check_questions(rubric: list[RubricItem], questions: list[Question]) -> list[str]:
    """Several questions: every criterion belongs to exactly one known question, and every
    question has at least one criterion. One question: criteria name no question."""
    if not questions:
        tagged = [i.id for i in rubric if i.question_id]
        return [f"Criteria {tagged} name a question, but the answer key lists no questions"] if tagged else []
    errors = []
    ids = [q.id for q in questions]
    if len(set(ids)) != len(ids):
        errors.append("Question ids must be unique")
    labels = [(q.label or q.id).strip().lower() for q in questions]
    if len(set(labels)) != len(labels):
        errors.append("Question labels must be unique")
    for i in rubric:
        if i.question_id not in ids:
            errors.append(f"Criterion '{i.criterion or i.id}' must say which question it belongs to"
                          if not i.question_id else f"Criterion '{i.id}' names unknown question '{i.question_id}'")
    for q in questions:
        if not any(i.question_id == q.id for i in rubric):
            errors.append(f"Question {q.label or q.id} has no rubric criteria")
    return errors
