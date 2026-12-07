from types import SimpleNamespace

import pytest

from app.answer_key.validator import validate
from app.grading.grader import enforce_rubric, grade
from app.grading.normalize import normalized_score
from app.publisher.browser_selectors import gradebook_url
from app.publisher.jobs import choose_method
from app.schemas import CriterionResult, RubricItem, ScoreResult, StudentResponse
from app.submissions.classroom import drive_file_ids, map_status

RUBRIC = [
    {"id": "def", "criterion": "Defines Newton's second law with formula", "marks": 2},
    {"id": "fbd", "criterion": "Labelled free-body diagram of the block", "marks": 3,
     "breakdown": {"forces": 2, "labels": 1}, "is_diagram": True},
]


def crit(cid, awarded, source="rubric", review=False):
    return CriterionResult(criterion_id=cid, awarded=awarded, source=source, match="partial",
                           evidence="x", reason="y", needs_review=review)


# ---------- normalisation ----------
@pytest.mark.parametrize("score,expected", [(0, 0.0), (10, 1.0), (5, 0.5), (12, 1.0), (-3, 0.0)])
def test_normalized(score, expected):
    assert normalized_score(score, 0, 10) == expected


def test_normalized_shifted_min():
    assert normalized_score(6, 2, 10) == 0.5


def test_normalized_rejects_bad_range():
    with pytest.raises(ValueError):
        normalized_score(5, 10, 10)


# ---------- rubric validator ----------
def test_validator_ok():
    errors, warnings = validate([RubricItem(**r) for r in RUBRIC], 5)
    assert errors == [] and warnings == []


def test_validator_marks_dont_add_up():
    errors, _ = validate([RubricItem(**r) for r in RUBRIC], 10)
    assert errors == ["Marks sum to 5, total is 10"]


def test_validator_bad_breakdown():
    items = [RubricItem(id="a", criterion="Draws the full circuit diagram", marks=3, breakdown={"x": 1})]
    errors, _ = validate(items, 3)
    assert "breakdown sums to 1" in errors[0]


def test_validator_warns_on_vague():
    items = [RubricItem(id="a", criterion="Explains well", marks=5)]
    errors, warnings = validate(items, 5)
    assert errors == [] and len(warnings) == 1


def test_validator_duplicate_ids():
    items = [RubricItem(id="a", criterion="First thing to check here", marks=1),
             RubricItem(id="a", criterion="Second thing to check here", marks=1)]
    errors, _ = validate(items, 2)
    assert "unique" in errors[0]


# ---------- rubric enforcement ----------
def test_enforce_clamps_over_award():
    fixed, problems = enforce_rubric(ScoreResult(criteria=[crit("def", 5), crit("fbd", 1)]), RUBRIC)
    assert fixed[0].awarded == 2 and fixed[0].needs_review
    assert any("clamped" in p for p in problems)


def test_enforce_detects_missing_and_invented():
    _, problems = enforce_rubric(ScoreResult(criteria=[crit("def", 1), crit("bonus", 1)]), RUBRIC)
    assert any("skipped" in p for p in problems)
    assert any("invented" in p for p in problems)


# ---------- grade() with a fake Claude ----------
class FakeClaude:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = 0
        self.beta = SimpleNamespace(messages=SimpleNamespace(parse=self._parse))

    def _parse(self, **kw):
        assert kw["model"] == "claude-opus-5-5"
        assert kw["output_format"] is ScoreResult
        self.calls += 1
        return SimpleNamespace(stop_reason="end_turn", parsed_output=self.results.pop(0))


KEY = SimpleNamespace(question="Q", reference_answer="A", rubric=RUBRIC, diagram_paths=[],
                      total_marks=5, min_marks=0)


def sub(**kw):
    base = dict(status="turned_in", text="F = ma", file_paths=[], skipped_files=[])
    return SimpleNamespace(**{**base, **kw})


def test_grade_clean():
    fake = FakeClaude(ScoreResult(criteria=[crit("def", 2), crit("fbd", 2)]))
    o = grade(KEY, sub(), client=fake)
    assert (o.score, o.normalized, o.needs_review) == (4, 0.8, False)


def test_grade_interpreted_is_flagged():
    fake = FakeClaude(ScoreResult(criteria=[crit("def", 2), crit("fbd", 1, source="interpreted", review=True)]))
    o = grade(KEY, sub(), client=fake)
    assert o.needs_review and "vague rubric item interpreted" in o.review_reasons


def test_grade_skipped_attachment_is_flagged():
    fake = FakeClaude(ScoreResult(criteria=[crit("def", 2), crit("fbd", 3)]))
    o = grade(KEY, sub(skipped_files=["notes.docx"]), client=fake)
    assert any("notes.docx" in r for r in o.review_reasons)


def test_grade_retries_when_criterion_missing():
    fake = FakeClaude(ScoreResult(criteria=[crit("def", 2)]),
                      ScoreResult(criteria=[crit("def", 2), crit("fbd", 3)]))
    o = grade(KEY, sub(), client=fake)
    assert fake.calls == 2 and o.score == 5 and not o.needs_review


def test_grade_no_response_skips_claude():
    o = grade(KEY, sub(status="no_response"), client=None)
    assert o.score == 0 and not o.needs_review


# ---------- Classroom mapping / Service V ----------
def test_map_status():
    assert map_status({"state": "TURNED_IN"}) == "turned_in"
    assert map_status({"state": "TURNED_IN", "late": True}) == "late"
    assert map_status({"state": "CREATED"}) == "no_response"


def test_drive_file_ids():
    s = {"assignmentSubmission": {"attachments": [{"driveFile": {"id": "f1"}}, {"link": {}}]}}
    assert drive_file_ids(s) == ["f1"]


def test_choose_method():
    assert choose_method({"associatedWithDeveloper": True}) == "api"
    assert choose_method({}) == "browser"


def test_gradebook_url_matches_users_link():
    assert gradebook_url("871022945550") == \
        "https://classroom.google.com/u/0/c/ODcxMDIyOTQ1NTUw/gb/sort-name/default"


def test_student_response_kind():
    assert StudentResponse(text="a").kind == "text"
    assert StudentResponse(file_paths=["x"]).kind == "image"
    assert StudentResponse(text="a", file_paths=["x"]).kind == "text+image"


def test_db_url_normalization():
    from app.db import normalize_url
    neon = "postgresql://u:p@ep-x.aws.neon.tech/neondb?sslmode=require"
    assert normalize_url(neon) == "postgresql+psycopg://u:p@ep-x.aws.neon.tech/neondb?sslmode=require"
    assert normalize_url("postgres://u:p@h/db").startswith("postgresql+psycopg://")
    assert normalize_url("sqlite:///./x.db") == "sqlite:///./x.db"


def test_email_allow_list(monkeypatch):
    from app.auth import router
    monkeypatch.setattr(router, "get_settings", lambda: SimpleNamespace(allowed_emails=" A@x.com, b@y.com "))
    assert router.email_allowed("a@x.com")
    assert not router.email_allowed("evil@z.com")
    monkeypatch.setattr(router, "get_settings", lambda: SimpleNamespace(allowed_emails=""))
    assert router.email_allowed("anyone@z.com")


# ---------- direct page reading (no OCR) ----------
def _photo(path, size=(3000, 2000), mode="RGB"):
    from PIL import Image
    Image.new(mode, size, "white").save(path)
    return path


def test_prepare_shrinks_photos_and_skips_unknown(tmp_path):
    from PIL import Image
    from app.submissions.files import MAX_SIDE, prepare
    big = _photo(tmp_path / "page1.jpg")
    pdf = tmp_path / "answer.pdf"
    pdf.write_bytes(b"%PDF-1.4 minimal")
    doc = tmp_path / "notes.docx"
    doc.write_bytes(b"PK")
    ready, skipped = prepare([big, pdf, doc], tmp_path / "out")
    assert skipped == ["notes.docx"]
    assert ready[1] == str(pdf)
    with Image.open(ready[0]) as im:
        assert max(im.size) == MAX_SIDE


def test_grader_sends_pages_to_claude(tmp_path):
    from app.grading.grader import build_content
    page = _photo(tmp_path / "p.png", (100, 100))
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4 minimal")
    blocks = build_content(KEY, sub(text="", file_paths=[str(page), str(pdf)]))
    kinds = [b["type"] for b in blocks]
    assert kinds.count("image") == 1 and kinds.count("document") == 1
    assert blocks[0].get("cache_control") == {"type": "ephemeral"}  # rubric cached
    doc = next(b for b in blocks if b["type"] == "document")
    assert doc["source"]["media_type"] == "application/pdf"


def test_missing_page_gives_clear_error():
    from app.grading.grader import GradingError
    with pytest.raises(GradingError, match="Sync the submissions again"):
        grade(KEY, sub(file_paths=["/nonexistent/p.png"]), client=FakeClaude())
