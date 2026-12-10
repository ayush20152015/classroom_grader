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
    # which question this criterion belongs to (assignments with several questions)
    question_id: str | None = None


class Question(BaseModel):
    """One question of a multi-question assignment."""

    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,20}$")
    label: str = ""  # how students write it, e.g. "1", "Q1", "2(a)"; defaults to the id
    text: str = ""
    reference_answer: str = ""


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


class PageQuestions(BaseModel):
    """Which questions one page answers (splitting a submission by question)."""

    page: int
    question_ids: list[str]  # empty: blank, cover page or no answer on it
    confidence: Literal["high", "low"]


class SegmentResult(BaseModel):
    pages: list[PageQuestions]


class ReferencePage(BaseModel):
    """Which questions and rubric criteria a page of the teacher's reference material is for."""

    page: int
    question_ids: list[str]
    criterion_ids: list[str]  # empty: nothing on the page supports a criterion (cover page etc.)
    confidence: Literal["high", "low"]


class ReferenceTags(BaseModel):
    pages: list[ReferencePage]


class TranscribedPage(BaseModel):
    page: int
    text: str  # what is written on the page, equations as plain text; "" if blank
    question_ids: list[str] = []  # the questions answered on it


class FinalAnswer(BaseModel):
    question_id: str
    answer: str  # the student's final result for that question, as written; "" if none


class Transcript(BaseModel):
    """A student's answer sheet as text (for comparing answers by content, not looks)."""

    pages: list[TranscribedPage]
    final_answers: list[FinalAnswer]
