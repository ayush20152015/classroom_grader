"""Service II: rubric checks at upload time.

The teacher's rubric is binding, so problems go back to the teacher:
  errors   → block grading (422)
  warnings → allowed, but shown up front (model will interpret these items)
"""

from app.schemas import RubricItem

VAGUE_WORDS = {"well", "good", "properly", "correctly", "appropriately", "clearly", "nicely"}
EPS = 1e-6


def validate(rubric: list[RubricItem], total: float) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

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
