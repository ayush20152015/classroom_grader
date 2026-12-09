"""Shared Pydantic types (class diagrams from the design notes)."""

from typing import Literal

from pydantic import BaseModel, Field


class RubricItem(BaseModel):
    id: str
    criterion: str
    marks: float = Field(gt=0)
    # optional finer split, e.g. {"structure": 2, "labels": 1}
    breakdown: dict[str, float] | None = None
    is_diagram: bool = False


class StudentResponse(BaseModel):
    text: str = ""
    file_paths: list[str] = []

    @property
    def kind(self) -> Literal["text", "image", "text+image", "empty"]:
        if self.text.strip() and self.file_paths:
            return "text+image"
        if self.file_paths:
            return "image"
        if self.text.strip():
            return "text"
        return "empty"


class CriterionResult(BaseModel):
    """What Claude returns for each rubric item."""

    criterion_id: str
    awarded: float
    source: Literal["rubric", "interpreted"]
    match: Literal["equivalent", "partial", "different", "not_attempted"]
    evidence: str
    reason: str
    needs_review: bool


class ScoreResult(BaseModel):
    criteria: list[CriterionResult]


class CriterionVerdict(BaseModel):
    """Verification of one cluster member against its representative, per criterion."""

    criterion_id: str
    # same = this answer has the same rubric-relevant content as the representative for
    # this criterion (steps, signs, constants, units, conclusions, diagram meaning)
    verdict: Literal["same", "different", "unsure"]
    note: str = ""  # what was compared, or what differs (quote the student)


class VerifyResult(BaseModel):
    criteria: list[CriterionVerdict]
