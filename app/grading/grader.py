"""Service IV: rubric-bound grading with an LLM (Gemini or Claude), enforced in code."""

from dataclasses import dataclass, field

from app.config import get_settings
from app.grading.normalize import normalized_score
from app.grading.prompts import render_rubric
from app.grading.providers import GradingError, Part, Provider, get_provider
from app.grading.usage import Usage
from app.schemas import CriterionResult, ScoreResult

__all__ = ["GradingError", "GradeOutcome", "build_parts", "enforce_rubric", "grade", "outcome_from_results"]


@dataclass
class GradeOutcome:
    score: float
    max_marks: float
    normalized: float
    breakdown: list[dict]
    needs_review: bool
    review_reasons: list[str] = field(default_factory=list)
    model: str = ""  # which model graded it ("" = no model needed, e.g. no submission)
    usage: Usage = field(default_factory=Usage)  # tokens spent (all calls, retries included)


def build_parts(key, sub) -> tuple[list[Part], list[Part]]:
    """(shared, student): shared = rubric + reference files, identical for every
    student (Claude caches it); student = this submission."""
    shared: list[Part] = [{"text": render_rubric(key.question, key.reference_answer, key.rubric, key.total_marks)}]
    for i, p in enumerate(key.diagram_paths, 1):
        shared += [{"text": f"[reference file {i}]"}, {"file": p}]

    student: list[Part] = [{"text": "STUDENT SUBMISSION"}]
    if sub.text.strip():
        student.append({"text": f"Typed answer:\n{sub.text}"})
    for i, p in enumerate(sub.file_paths, 1):
        student += [{"text": f"[student file {i}]"}, {"file": p}]
    if sub.skipped_files:
        student.append({"text": "Attachments that could not be included: " + ", ".join(sub.skipped_files)})
    return shared, student


def enforce_rubric(result: ScoreResult, rubric: list[dict]) -> tuple[list[CriterionResult], list[str]]:
    """The teacher's rubric is binding: check ids, clamp marks. Returns (criteria, problems)."""
    marks = {r["id"]: float(r["marks"]) for r in rubric}
    got = {c.criterion_id: c for c in result.criteria}
    problems = []

    missing = marks.keys() - got.keys()
    extra = got.keys() - marks.keys()
    if missing:
        problems.append(f"model skipped criteria: {sorted(missing)}")
    if extra:
        problems.append(f"model invented criteria: {sorted(extra)}")
    if len(result.criteria) != len(got):
        problems.append("model returned duplicate criteria")

    fixed = []
    for cid, maximum in marks.items():
        c = got.get(cid)
        if c is None:
            continue
        if not 0 <= c.awarded <= maximum:
            problems.append(f"{cid}: awarded {c.awarded:g} outside 0..{maximum:g}, clamped")
            c = c.model_copy(update={"awarded": min(max(c.awarded, 0.0), maximum), "needs_review": True})
        fixed.append(c)
    return fixed, problems


def review_reasons(criteria, sub, total: float) -> list[str]:
    s = get_settings()
    reasons = []
    if any(c.source == "interpreted" for c in criteria):
        reasons.append("vague rubric item interpreted")
    for c in criteria:
        if c.needs_review:
            reasons.append(f"{c.criterion_id}: {c.reason or 'flagged by the grader'}")
    if getattr(sub, "skipped_files", None):
        reasons.append(f"attachments not graded: {', '.join(sub.skipped_files)}")
    if any(abs(total - b) <= s.boundary_margin for b in s.grade_boundaries):
        reasons.append("total is near a grade boundary")
    return reasons


def _ask(provider: Provider, shared, student) -> ScoreResult:
    try:
        return provider(shared, student)
    except FileNotFoundError as e:
        raise GradingError(str(e))


def _zero(key, reason: str) -> list[CriterionResult]:
    return [
        CriterionResult(
            criterion_id=r["id"], awarded=0, source="rubric", match="not_attempted",
            evidence="", reason=reason, needs_review=False,
        )
        for r in key.rubric
    ]


FILES_REMOVED = ("This student's files were removed from storage to free space: fetch the submissions "
                 "from Classroom again before grading.")


def grade(key, sub, provider: Provider | None = None, parts=None) -> GradeOutcome:
    """Grade one submission against `key` (an AnswerKey, or one question of it). parts:
    the model input (shared, student) when the caller built it, e.g. one question's pages."""
    if getattr(sub, "files_removed", None):
        raise GradingError(FILES_REMOVED)
    # Nothing to grade → 0 without asking the model.
    if sub.status == "no_response":
        return _outcome(key, _zero(key, "No submission"), [])
    if not (sub.text or "").strip() and not sub.file_paths:
        if getattr(sub, "skipped_files", None):
            # Files were attached but none could be read: 0, and the teacher checks it.
            return _outcome(key, _zero(key, "No readable answer (attachments could not be read)"), [], sub)
        return _outcome(key, _zero(key, "Turned in empty: no answer text or files"), [])

    provider = provider or get_provider()
    shared, student = parts or build_parts(key, sub)

    usage = Usage()

    def ask():
        nonlocal usage
        try:
            return _ask(provider, shared, student)
        finally:
            usage = usage + getattr(provider, "last_usage", Usage())

    criteria, problems = enforce_rubric(ask(), key.rubric)
    if any("skipped" in p or "invented" in p or "duplicate" in p for p in problems):
        # one retry with the same input; if still wrong, keep what matches and flag it
        criteria, problems = enforce_rubric(ask(), key.rubric)

    out = _outcome(key, criteria, problems, sub)
    out.model = getattr(provider, "last_model", "") or getattr(provider, "name", "")
    out.usage = usage
    return out


def _outcome(key, criteria, problems, sub=None) -> GradeOutcome:
    total = sum(c.awarded for c in criteria)
    reasons = list(problems)
    if sub is not None:
        reasons += review_reasons(criteria, sub, total)
    return GradeOutcome(
        score=total,
        max_marks=key.total_marks,
        normalized=normalized_score(total, key.min_marks, key.total_marks),
        breakdown=[c.model_dump() for c in criteria],
        needs_review=bool(reasons),
        review_reasons=reasons,
    )


def outcome_from_results(key, sub, criteria: list[CriterionResult]) -> tuple[GradeOutcome | None, list[str]]:
    """A grade Claude made in the Claude app (through the connector), checked exactly
    like a grade from the API: (outcome, problems that block saving it)."""
    fixed, problems = enforce_rubric(ScoreResult(criteria=criteria), key.rubric)
    blocking = [p for p in problems if "skipped" in p or "invented" in p or "duplicate" in p]
    if blocking:
        return None, blocking
    return _outcome(key, fixed, problems, sub), []
