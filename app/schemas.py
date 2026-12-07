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
    diagram_paths: list[str] = []

    @property
    def kind(self) -> Literal["text", "image", "text+image", "empty"]:
        if self.text.strip() and self.diagram_paths:
            return "text+image"
        if self.diagram_paths:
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
