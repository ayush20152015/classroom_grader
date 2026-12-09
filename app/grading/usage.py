"""Token accounting: what each grading step costs, measured from the API's own usage
numbers where there are any, estimated otherwise (images Claude reads in the Claude app).

Estimates follow Anthropic's image guidance (about width x height / 750 tokens per image)
and ~4 characters per text token. They are marked estimated=True.
"""

import math
from dataclasses import asdict, dataclass

from sqlalchemy import case, func
from sqlalchemy.orm import Session


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    calls: int = 0
    model: str = ""

    def __add__(self, o: "Usage") -> "Usage":
        return Usage(self.input_tokens + o.input_tokens, self.output_tokens + o.output_tokens,
                     self.cache_read_tokens + o.cache_read_tokens, self.cache_write_tokens + o.cache_write_tokens,
                     self.calls + o.calls, o.model or self.model)

    def as_dict(self) -> dict:
        return asdict(self)


def _n(x) -> int:
    try:
        return int(x or 0)
    except (TypeError, ValueError):
        return 0


def from_claude(resp, model: str = "") -> Usage:
    u = getattr(resp, "usage", None)
    if u is None:
        return Usage(calls=1, model=model)
    return Usage(_n(getattr(u, "input_tokens", 0)), _n(getattr(u, "output_tokens", 0)),
                 _n(getattr(u, "cache_read_input_tokens", 0)), _n(getattr(u, "cache_creation_input_tokens", 0)),
                 1, model)


def from_gemini(resp, model: str = "") -> Usage:
    u = getattr(resp, "usage_metadata", None)
    if u is None:
        return Usage(calls=1, model=model)
    out = _n(getattr(u, "candidates_token_count", 0)) + _n(getattr(u, "thoughts_token_count", 0))
    cached = _n(getattr(u, "cached_content_token_count", 0))
    return Usage(_n(getattr(u, "prompt_token_count", 0)) - cached, out, cached, 0, 1, model)


def image_tokens(width: int, height: int) -> int:
    return math.ceil(width * height / 750)


def text_tokens(text: str) -> int:
    return math.ceil(len(text or "") / 4)


def record(db: Session, coursework_id: str, kind: str, usage: Usage, submission_id: str | None = None,
           estimated: bool = False) -> None:
    from app.models import UsageEvent

    db.add(UsageEvent(coursework_id=coursework_id, submission_id=submission_id, kind=kind, model=usage.model,
                      input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                      cache_read_tokens=usage.cache_read_tokens, cache_write_tokens=usage.cache_write_tokens,
                      estimated=estimated))


def summary(db: Session, coursework_id: str) -> dict:
    """Tokens per step for one assignment, and how its grades were made."""
    from app.models import Grade, Submission, UsageEvent

    rows = (db.query(UsageEvent.kind, func.count(), func.sum(UsageEvent.input_tokens), func.sum(UsageEvent.output_tokens),
                     func.sum(UsageEvent.cache_read_tokens), func.sum(UsageEvent.cache_write_tokens),
                     func.max(case((UsageEvent.estimated.is_(True), 1), else_=0)))
            .filter(UsageEvent.coursework_id == coursework_id).group_by(UsageEvent.kind).all())
    by_kind = {k: {"events": c, "input_tokens": int(i or 0), "output_tokens": int(o or 0),
                   "cache_read_tokens": int(cr or 0), "cache_write_tokens": int(cw or 0), "estimated": bool(est)}
               for k, c, i, o, cr, cw, est in rows}
    total = {f: sum(v[f] for v in by_kind.values())
             for f in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")}
    modes: dict[str, int] = {}
    for (mode,) in (db.query(Grade.grading_mode).join(Submission, Grade.submission_id == Submission.id)
                    .filter(Submission.coursework_id == coursework_id)):
        modes[mode or "individual"] = modes.get(mode or "individual", 0) + 1
    graded = sum(modes.values())
    return {
        "by_step": by_kind,
        "total": total,
        "grades_by_mode": modes,
        "detailed_grading_rate": round((modes.get("individual", 0) + modes.get("representative", 0)) / graded, 3)
        if graded else None,
        "tokens_per_graded_submission": round((total["input_tokens"] + total["output_tokens"]) / graded) if graded else None,
    }
