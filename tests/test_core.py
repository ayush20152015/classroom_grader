from types import SimpleNamespace

import pytest

from app.answer_key.validator import validate
from app.grading.grader import build_parts, enforce_rubric, grade
from app.grading.normalize import normalized_score
from app.publisher.browser_selectors import gradebook_url, student_work_url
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
class FakeLLM:
    """Stands in for a provider: returns queued ScoreResults, counts calls."""
    name = "fake"

    def __init__(self, *results):
        self.results = list(results)
        self.calls = 0

    def __call__(self, shared, student):
        from app.submissions.files import read_file
        for p in shared + student:  # touch files like a real provider would
            if "file" in p:
                read_file(p["file"])
        self.calls += 1
        return self.results.pop(0)


KEY = SimpleNamespace(question="Q", reference_answer="A", rubric=RUBRIC, diagram_paths=[],
                      total_marks=5, min_marks=0)


def sub(**kw):
    base = dict(status="turned_in", text="F = ma", file_paths=[], skipped_files=[])
    return SimpleNamespace(**{**base, **kw})


def test_grade_clean():
    fake = FakeLLM(ScoreResult(criteria=[crit("def", 2), crit("fbd", 2)]))
    o = grade(KEY, sub(), provider=fake)
    assert (o.score, o.normalized, o.needs_review) == (4, 0.8, False)


def test_grade_interpreted_is_flagged():
    fake = FakeLLM(ScoreResult(criteria=[crit("def", 2), crit("fbd", 1, source="interpreted", review=True)]))
    o = grade(KEY, sub(), provider=fake)
    assert o.needs_review and "vague rubric item interpreted" in o.review_reasons


def test_grade_skipped_attachment_is_flagged():
    fake = FakeLLM(ScoreResult(criteria=[crit("def", 2), crit("fbd", 3)]))
    o = grade(KEY, sub(skipped_files=["notes.docx"]), provider=fake)
    assert any("notes.docx" in r for r in o.review_reasons)


def test_grade_retries_when_criterion_missing():
    fake = FakeLLM(ScoreResult(criteria=[crit("def", 2)]),
                      ScoreResult(criteria=[crit("def", 2), crit("fbd", 3)]))
    o = grade(KEY, sub(), provider=fake)
    assert fake.calls == 2 and o.score == 5 and not o.needs_review


def test_grade_no_response_skips_claude():
    o = grade(KEY, sub(status="no_response"), provider=None)
    assert o.score == 0 and not o.needs_review


def test_grade_empty_turn_in_is_zero_without_llm():
    o = grade(KEY, sub(text="  ", file_paths=[]), provider=None)
    assert o.score == 0 and o.normalized == 0 and not o.needs_review
    assert o.breakdown[0]["reason"].startswith("Turned in empty")


def test_grade_only_unreadable_files_is_zero_and_flagged():
    o = grade(KEY, sub(text="", file_paths=[], skipped_files=["essay.docx"]), provider=None)
    assert o.score == 0 and o.needs_review
    assert any("essay.docx" in r for r in o.review_reasons)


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


def _pages(tmp_path):
    page = _photo(tmp_path / "p.png", (100, 100))
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4 minimal")
    return build_parts(KEY, sub(text="", file_paths=[str(page), str(pdf)]))


def test_claude_blocks(tmp_path):
    from app.grading.providers import ClaudeProvider
    shared, student = _pages(tmp_path)
    blocks = ClaudeProvider(client=object()).blocks(shared, student)
    kinds = [b["type"] for b in blocks]
    assert kinds.count("image") == 1 and kinds.count("document") == 1
    assert blocks[len(shared) - 1].get("cache_control") == {"type": "ephemeral"}  # rubric cached
    assert next(b for b in blocks if b["type"] == "document")["source"]["media_type"] == "application/pdf"


def test_gemini_parts(tmp_path):
    from app.grading.providers import GeminiProvider
    shared, student = _pages(tmp_path)
    parts = GeminiProvider(client=object()).parts(shared, student)
    mimes = [p.inline_data.mime_type for p in parts if p.inline_data]
    assert mimes == ["image/png", "application/pdf"]
    assert parts[0].text.startswith("QUESTION:")


class _Resp:
    def __init__(self, parsed=None, text=""):
        self.parsed, self.text, self.candidates = parsed, text, []


def _gemini_with(*outcomes):
    from app.grading.providers import GeminiProvider
    calls = []

    def generate_content(**kw):
        calls.append(kw)
        o = outcomes[len(calls) - 1]
        if isinstance(o, Exception):
            raise o
        return o

    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    return GeminiProvider(client=client), calls


def test_gemini_uses_schema_and_retries_rate_limit():
    from google.genai import errors
    good = ScoreResult(criteria=[crit("def", 2), crit("fbd", 3)])
    limited = errors.APIError(429, {"error": {"message": "quota", "status": "RESOURCE_EXHAUSTED"}})
    prov, calls = _gemini_with(limited, _Resp(parsed=good))
    waits = []
    assert prov([{"text": "x"}], [{"text": "y"}], sleep=waits.append) == good
    assert waits == [20] and len(calls) == 2
    assert calls[0]["model"] == "gemini-3.8-flash"
    assert calls[0]["config"].response_schema is ScoreResult


def test_gemini_falls_back_to_text_json():
    good = ScoreResult(criteria=[crit("def", 2), crit("fbd", 3)])
    prov, _ = _gemini_with(_Resp(parsed=None, text=good.model_dump_json()))
    assert prov([{"text": "x"}], []) == good


def test_gemini_garbage_is_grading_error():
    from app.grading.providers import GradingError
    prov, _ = _gemini_with(_Resp(parsed=None, text="sorry"))
    with pytest.raises(GradingError):
        prov([{"text": "x"}], [])


def test_unknown_provider():
    from app.grading.providers import GradingError, get_provider
    with pytest.raises(GradingError, match="Unknown LLM_PROVIDER"):
        get_provider("gpt")


def test_missing_page_gives_clear_error():
    from app.grading.grader import GradingError
    with pytest.raises(GradingError, match="Fetch the submissions again"):
        grade(KEY, sub(file_paths=["/nonexistent/p.png"]), provider=FakeLLM())


# ---------- free-tier model rotation ----------
def test_choose_models_auto_order():
    from app.grading.providers import choose_models
    avail = ["gemini-3.8-flash", "gemini-3.8-flash-lite", "gemini-3.8-flash-tts", "gemini-3.8-pro",
             "gemma-4-12b-it", "gemma-4-31b-it", "gemma-4-1b-it", "text-embedding-005"]
    assert choose_models("auto", "gemini-3.8-flash", avail) == [
        "gemini-3.8-flash", "gemini-3.8-flash-lite", "gemma-4-31b-it", "gemma-4-12b-it"]
    assert choose_models("a, b", "x", avail) == ["a", "b"]


def test_gemini_moves_to_next_model_when_daily_quota_is_out(monkeypatch):
    from google.genai import errors

    import app.grading.providers as pv
    good = ScoreResult(criteria=[crit("def", 2), crit("fbd", 3)])
    daily = errors.APIError(429, {"error": {"message": "quota GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                                            "status": "RESOURCE_EXHAUSTED"}})
    prov, calls = _gemini_with(daily, _Resp(parsed=None, text=f"Here you go:\n```json\n{good.model_dump_json()}\n```"))
    monkeypatch.setattr(pv, "_exhausted", {})
    monkeypatch.setattr(prov, "models", lambda: ["gemini-3.8-flash", "gemma-4-31b-it"])
    assert prov([{"text": "x"}], [{"text": "y"}], sleep=lambda s: None) == good
    assert [c["model"] for c in calls] == ["gemini-3.8-flash", "gemma-4-31b-it"]
    assert calls[1]["config"] is None  # Gemma: prompt goes in the message instead
    assert prov.last_model == "gemma-4-31b-it"
    assert pv._exhausted.get("gemini-3.8-flash")  # remembered: skipped next time

    # all models out → one RateLimited for the queue to wait on
    monkeypatch.setattr(pv, "_exhausted", {"gemini-3.8-flash": 9e12, "gemma-4-31b-it": 9e12})
    with pytest.raises(pv.RateLimited) as e:
        prov([{"text": "x"}], [])
    assert e.value.daily


def test_student_work_url_goes_straight_to_the_assignment():
    assert student_work_url("871022945550", "749123456789") == (
        "https://classroom.google.com/u/0/c/ODcxMDIyOTQ1NTUw/a/NzQ5MTIzNDU2Nzg5"
        "/submissions/by-status/and-sort-last-name/all")
    # already-encoded ids pass through
    assert "/c/ODcxMDIyOTQ1NTUw/a/NzQ5" in student_work_url("ODcxMDIyOTQ1NTUw", "NzQ5")
