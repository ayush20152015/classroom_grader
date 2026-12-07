"""Service IV: rubric-bound grading with Claude, enforced in code."""

from dataclasses import dataclass, field

import anthropic

from app.config import get_settings
from app.grading.normalize import normalized_score
from app.grading.prompts import GRADING_PROMPT, render_rubric
from app.schemas import CriterionResult, ScoreResult
from app.submissions.files import content_block


class GradingError(Exception):
    pass


@dataclass
class GradeOutcome:
    score: float
    max_marks: float
    normalized: float
    breakdown: list[dict]
    needs_review: bool
    review_reasons: list[str] = field(default_factory=list)


def build_content(key, sub) -> list[dict]:
    # Stable part first (same for every student) and cached.
    content: list[dict] = [
        {"type": "text", "text": render_rubric(key.question, key.reference_answer, key.rubric, key.total_marks)}
    ]
    for i, p in enumerate(key.diagram_paths, 1):
        content += [{"type": "text", "text": f"[reference file {i}]"}, content_block(p)]
    content[-1]["cache_control"] = {"type": "ephemeral"}

    content.append({"type": "text", "text": "STUDENT SUBMISSION"})
    if sub.text.strip():
        content.append({"type": "text", "text": f"Typed answer:\n{sub.text}"})
    for i, p in enumerate(sub.file_paths, 1):
        content += [{"type": "text", "text": f"[student file {i}]"}, content_block(p)]
    if sub.skipped_files:
        content.append({"type": "text", "text": "Attachments that could not be included: " + ", ".join(sub.skipped_files)})
    return content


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
    if any(c.needs_review for c in criteria):
        reasons.append("model flagged a criterion")
    if getattr(sub, "skipped_files", None):
        reasons.append(f"attachments not graded: {', '.join(sub.skipped_files)}")
    if any(abs(total - b) <= s.boundary_margin for b in s.grade_boundaries):
        reasons.append("total is near a grade boundary")
    return reasons


def _call_claude(client: anthropic.Anthropic, content: list[dict]):
    resp = client.beta.messages.parse(
        model=get_settings().claude_model,
        max_tokens=16000,
        system=GRADING_PROMPT,
        thinking={"type": "adaptive"},
        output_config={"effort": "high"},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        messages=[{"role": "user", "content": content}],
        output_format=ScoreResult,
    )
    if resp.stop_reason == "refusal":
        raise GradingError("Claude declined to grade this submission")
    if resp.stop_reason == "max_tokens" or resp.parsed_output is None:
        raise GradingError("Claude's grading output was incomplete")
    return resp.parsed_output


def grade(key, sub, client: anthropic.Anthropic | None = None) -> GradeOutcome:
    if sub.status == "no_response":
        crit = [
            CriterionResult(
                criterion_id=r["id"], awarded=0, source="rubric", match="not_attempted",
                evidence="", reason="No submission", needs_review=False,
            )
            for r in key.rubric
        ]
        return _outcome(key, crit, [])

    client = client or anthropic.Anthropic()
    try:
        content = build_content(key, sub)
    except FileNotFoundError as e:
        raise GradingError(str(e))

    criteria, problems = enforce_rubric(_call_claude(client, content), key.rubric)
    if any("skipped" in p or "invented" in p or "duplicate" in p for p in problems):
        # one retry with the same input; if still wrong, keep what matches and flag it
        criteria, problems = enforce_rubric(_call_claude(client, content), key.rubric)

    return _outcome(key, criteria, problems, sub)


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
