"""Assignments with several questions: splitting answers by question, retrieving only a
question's reference pages, grading one question at a time, groups per question, and the
connector's per-question tools. Models are faked; no real API is called."""

import io
import json
import os
import tempfile

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/test.db")
os.environ.setdefault("WORKER_THREADS", "0")
os.environ.setdefault("STORAGE_DIR", tempfile.mkdtemp())

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from app.answer_key.validator import validate  # noqa: E402
from app.auth.router import current_user  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.grading import clustering, per_question, references, representative, segmentation  # noqa: E402
from app.grading.questions import question_key, split_text  # noqa: E402
from app.grading.usage import Usage  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AnswerKey, ClusterRun, Grade, Job, QuestionGrade, Submission, User  # noqa: E402
from app.schemas import (CriterionResult, CriterionVerdict, PageQuestions, Question, RubricItem,  # noqa: E402
                         ScoreResult, SegmentResult, VerifyResult)
from app.storage import store  # noqa: E402

init_db()

QS = [{"id": "q1", "label": "1", "text": "State Newton's second law.", "reference_answer": "F = ma"},
      {"id": "q2", "label": "2", "text": "2 kg, 8 N: find a.", "reference_answer": "4 m/s^2"}]
RUBRIC = [{"id": "c1", "criterion": "States F = ma", "marks": 2, "question_id": "q1"},
          {"id": "c2", "criterion": "Computes a = 4 m/s^2", "marks": 2, "question_id": "q2"},
          {"id": "c3", "criterion": "Gives units m/s^2", "marks": 1, "question_id": "q2"}]


def _page(mark: int | None, size=(300, 400)):
    """A page with `mark` boxes drawn on it (None: blank)."""
    im = Image.new("RGB", size, "white")
    if mark:
        d = ImageDraw.Draw(im)
        for i in range(mark):
            d.rectangle((20 + 60 * i, 40, 60 + 60 * i, 200), fill="black")
    return im


def _pdf(marks) -> bytes:
    imgs = [_page(m) for m in marks]
    buf = io.BytesIO()
    imgs[0].save(buf, "PDF", save_all=True, append_images=imgs[1:])
    return buf.getvalue()


def _png(mark=3) -> bytes:
    buf = io.BytesIO()
    _page(mark).save(buf, "PNG")
    return buf.getvalue()


def ink(jpeg: bytes) -> int:
    """How many boxes a page has: tells the fakes which page they were shown."""
    with Image.open(io.BytesIO(jpeg)) as im:
        g = im.convert("L").resize((300, 400))
        row = [g.getpixel((x, 120)) < 128 for x in range(300)]
    return sum(1 for i in range(1, 300) if row[i] and not row[i - 1])


class Fake:
    """Pages with 1 box answer q1, 2 boxes answer q2 (both: 3 boxes). Grades by what it is shown."""

    name = "fake"
    last_model = "fake"

    def __init__(self, seg_fail=False):
        self.calls, self.seg_fail = [], seg_fail
        self.last_usage = Usage()

    @staticmethod
    def _seen(parts):
        out = []
        for p in parts:
            if "bytes" in p:
                out.append(ink(p["bytes"]))
            elif "file" in p:
                out.append(p["file"])
        return out

    def segment(self, shared, student):
        if self.seg_fail:
            raise RuntimeError("model down")
        self.last_usage = Usage(100, 10, 0, 0, 1, "fake-small")
        pages, n = [], None
        for p in student:
            if "text" in p and p["text"].startswith("[page "):
                n = int(p["text"][6:-1])
            elif "bytes" in p:
                k = ink(p["bytes"])
                ids = {1: ["q1"], 2: ["q2"], 3: ["q1", "q2"]}.get(k, [])
                pages.append(PageQuestions(page=n, question_ids=ids, confidence="high"))
        self.calls.append(("segment", len(pages)))
        return SegmentResult(pages=pages)

    def tag_reference(self, shared, student):
        """Reference pages: 1 box = q1 (c1), 2 boxes = q2 (c2, c3), 3 = both, 5 = c2."""
        if self.seg_fail:
            raise RuntimeError("model down")
        from app.schemas import ReferencePage, ReferenceTags
        self.last_usage = Usage(100, 10, 0, 0, 1, "fake-small")
        pages, n = [], None
        for p in student:
            if "text" in p and p["text"].startswith("[page "):
                n = int(p["text"][6:-1])
            elif "bytes" in p:
                q, c = {1: (["q1"], ["c1"]), 2: (["q2"], ["c2", "c3"]), 3: (["q1", "q2"], ["c1", "c2", "c3"]),
                        5: (["q2"], ["c2"])}.get(ink(p["bytes"]), ([], []))
                pages.append(ReferencePage(page=n, question_ids=q, criterion_ids=c, confidence="high"))
        self.calls.append(("tag_reference", len(pages)))
        return ReferenceTags(pages=pages)

    def __call__(self, shared, student):
        rubric = shared[0]["text"]
        ids = [c["id"] for c in RUBRIC if f"id={c['id']} " in rubric]
        self.calls.append(("grade", ids, self._seen(shared[1:]), self._seen(student)))
        self.last_usage = Usage(1000, 100, 0, 0, 1, "fake")
        text = " ".join(p.get("text", "") for p in student)
        if "nothing here" in text and not any("bytes" in p or "file" in p for p in student[1:]):
            return ScoreResult(criteria=[CriterionResult(criterion_id=i, awarded=0, source="rubric", match="not_attempted",
                                                         evidence="", reason="", needs_review=False) for i in ids])
        return ScoreResult(criteria=[CriterionResult(criterion_id=i, awarded=next(c["marks"] for c in RUBRIC if c["id"] == i),
                                                     source="rubric", match="equivalent", evidence="ok", reason="ok",
                                                     needs_review=False) for i in ids])

    def verify(self, shared, student):
        rubric = shared[0]["text"]
        ids = [c["id"] for c in RUBRIC if f"id={c['id']} " in rubric]
        self.calls.append(("verify", ids))
        self.last_usage = Usage(200, 20, 0, 0, 1, "fake-small")
        return VerifyResult(criteria=[CriterionVerdict(criterion_id=i, verdict="same") for i in ids])


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    st = get_settings()
    monkeypatch.setattr(st, "segment_method", "llm")
    monkeypatch.setattr(st, "llm_provider", "gemini")
    monkeypatch.setattr(st, "representative_grading", "off")
    monkeypatch.setattr(st, "reference_token_budget", 0)
    monkeypatch.setattr(st, "segment_side", 400)
    return st


def _key(cw, ref_marks=(1, 2), q2_file=False):
    with SessionLocal() as db:
        paths = [store().put(f"answer_keys/{cw}/ref.pdf", _pdf(ref_marks))] if ref_marks else []
        fq = {}
        if q2_file:
            paths.append(store().put(f"answer_keys/{cw}/q2.png", _png(5)))
            fq[paths[-1]] = "q2"
        k = AnswerKey(course_id="mq-c", coursework_id=cw, question="Newton quiz", total_marks=5, rubric=RUBRIC,
                      questions=QS, diagram_paths=paths, file_questions=fq or None)
        db.add(k)
        db.commit()
        return k.id


def _sub(cw, sid, marks=(1, 2, None), text="", status="turned_in"):
    with SessionLocal() as db:
        paths = [store().put(f"submissions/{cw}/{sid}/a.pdf", _pdf(list(marks)))] if marks else []
        db.merge(Submission(id=sid, course_id="mq-c", coursework_id=cw, student_id=sid, student_name=f"Student {sid}",
                            status=status, text=text, file_paths=paths, skipped_files=[]))
        db.commit()


# ---------- the answer key ----------

def test_split_text_at_labels():
    parts, missing = split_text("Q1. F = ma\nsome more\nQ2) a = 8/2 = 4 m/s^2", QS)
    assert parts["q1"].startswith("Q1. F = ma") and "some more" in parts["q1"] and "4 m/s^2" not in parts["q1"]
    assert parts["q2"].startswith("Q2)") and missing == []
    parts, missing = split_text("Answer 1: F=ma\nQuestion 2: 4", QS)
    assert parts["q1"] == "Answer 1: F=ma" and parts["q2"] == "Question 2: 4"
    parts, missing = split_text("just F = ma and 4 m/s^2", QS)
    assert missing == ["q1", "q2"] and parts["q1"] == parts["q2"] == "just F = ma and 4 m/s^2"  # never hidden
    # "12" must not be read as label "1"
    parts, missing = split_text("12 apples\n2. four", QS)
    assert missing == ["q1"] and parts["q2"] == "12 apples\n2. four"  # text before a label is kept


def test_validator_questions():
    items = [RubricItem(**r) for r in RUBRIC]
    qs = [Question(**q) for q in QS]
    assert validate(items, 5, qs)[0] == []
    bad = items[:1] + [items[1].model_copy(update={"question_id": None}), items[2]]
    assert any("must say which question" in e for e in validate(bad, 5, qs)[0])
    assert any("no rubric criteria" in e for e in validate(items, 5, qs + [Question(id="q3", label="3")])[0])
    assert any("lists no questions" in e for e in validate(items, 5, [])[0])


def test_question_key_has_only_its_criteria():
    k = AnswerKey(id=1, question="Newton quiz", rubric=RUBRIC, questions=QS, total_marks=5)
    qk = question_key(k, "q2")
    assert [r["id"] for r in qk.rubric] == ["c2", "c3"] and qk.total_marks == 3
    assert "Question 2" in qk.question and qk.reference_answer == "4 m/s^2"


def test_upload_answer_key_with_questions_queues_indexing():
    with SessionLocal() as db:
        u = db.query(User).filter_by(email="mq@example.com").one_or_none() or User(email="mq@example.com", encrypted_token="")
        db.add(u)
        db.commit()
        uid = u.id
    app.dependency_overrides[current_user] = lambda: SessionLocal().get(User, uid)
    try:
        c = TestClient(app)
        r = c.post("/courses/c/assignments/mq-up1/answer-key",
                   data={"rubric": json.dumps(RUBRIC), "total_marks": "5", "questions": json.dumps(QS),
                         "question_files_for": json.dumps(["q2"])},
                   files=[("diagrams", ("ref.pdf", _pdf([1, 2]), "application/pdf")),
                          ("question_files", ("q2.png", _png(), "image/png"))])
        assert r.status_code == 201, r.text
        assert r.json()["questions"] == 2
        got = c.get("/courses/c/assignments/mq-up1/answer-key").json()
        assert [q["id"] for q in got["questions"]] == ["q1", "q2"] and list(got["file_questions"].values()) == ["q2"]
        with SessionLocal() as db:
            assert db.query(Job).filter_by(kind="index_key", ref=str(got["key_id"])).count() == 1
        bad = c.post("/courses/c/assignments/mq-up1/answer-key",
                     data={"rubric": json.dumps(RUBRIC), "total_marks": "5", "questions": json.dumps(QS),
                           "question_files_for": json.dumps(["nope"])},
                     files=[("question_files", ("q2.png", _png(), "image/png"))])
        assert bad.status_code == 422
        with SessionLocal() as db:  # don't leave the job for other tests' workers
            db.query(Job).filter_by(kind="index_key").delete()
            db.commit()
    finally:
        app.dependency_overrides.pop(current_user, None)


# ---------- reference retrieval ----------

def test_reference_pages_are_tagged_and_selected_per_question():
    kid = _key("mq-r1", ref_marks=(1, 2, None, 3), q2_file=True)
    with SessionLocal() as db:
        key = db.get(AnswerKey, kid)
        assert references.select(db, key, "q1") == (None, {"fallback": "not indexed"})
        fake = Fake()
        references.index_key(db, key, provider=fake)
        chunks = references.pages(db, kid)
        assert len(chunks) == 5 and fake.calls == [("tag_reference", 4)]  # the blank page isn't sent
        tags = {(c.file_index, c.page): (c.question_ids, c.criterion_ids, c.tagged_by) for c in chunks}
        assert tags[(1, 1)] == (["q1"], ["c1"], "llm") and tags[(1, 2)] == (["q2"], ["c2", "c3"], "llm")
        assert tags[(2, 1)] == (["q2"], ["c2"], "teacher")
        q1, info = references.select(db, key, "q1")
        assert [(c.file_index, c.page) for c in q1] == [(1, 1), (1, 4)]
        q2, _ = references.select(db, key, "q2")
        assert [(c.file_index, c.page) for c in q2] == [(1, 2), (1, 4), (2, 1)]
        parts, _ = references.reference_parts(db, key, "q1")
        assert sum("file" in p for p in parts) == 2 and "2 of 5" in parts[-1]["text"]


def test_reference_tagging_failure_sends_every_page():
    kid = _key("mq-r2")
    with SessionLocal() as db:
        key = db.get(AnswerKey, kid)
        references.index_key(db, key, provider=Fake(seg_fail=True))
        for q in ("q1", "q2"):
            chosen, _ = references.select(db, key, q)
            assert len(chosen) == 2


def test_reference_budget_keeps_most_similar_pages(settings, monkeypatch):
    from tests.test_representative import FakeEmbedder

    class Emb(FakeEmbedder):
        def embed(self, item):
            if item.text is not None:
                return [1, 0, 0, 0] if "Question 1" in item.text else [0, 1, 0, 0]
            k = ink(item.image)
            return {1: [1, 0, 0, 0], 2: [0.9, 0.1, 0, 0], 3: [0, 1, 0, 0]}.get(k, [0, 0, 1, 0])

    monkeypatch.setattr(settings, "segment_method", "embedding")
    monkeypatch.setattr(settings, "reference_token_budget", 1)  # every page is over: keeps nothing extra
    kid = _key("mq-r3", ref_marks=(1, 2, 3))
    with SessionLocal() as db:
        key = db.get(AnswerKey, kid)
        references.index_key(db, key, embedder=Emb())
        monkeypatch.setattr(settings, "reference_token_budget", 700)  # room for one 600x800 page (640 tokens)
        chosen, info = references.select(db, key, "q1")
        assert len(chosen) == 1 and chosen[0].page == 1 and info["dropped_for_budget"] >= 1


# ---------- splitting a submission ----------

def test_segmentation_llm_and_fallbacks():
    kid = _key("mq-s1", ref_marks=None)
    _sub("mq-s1", "mq-a", marks=(1, 2, None, 3), text="Q1. F = ma\nQ2. a = 4")
    with SessionLocal() as db:
        key, sub = db.get(AnswerKey, kid), db.get(Submission, "mq-a")
        fake = Fake()
        seg = segmentation.segment_submission(db, key, sub, provider=fake)
        assert fake.calls == [("segment", 3)]  # blank page 3 isn't sent
        assert segmentation.pages_for(seg, "q1") == ([1, 4], "pages matched to this question")
        assert segmentation.pages_for(seg, "q2")[0] == [2, 4]
        assert seg["text"]["q2"] == "Q2. a = 4"
        segmentation.segment_submission(db, key, sub, provider=fake)
        assert len(fake.calls) == 1  # cached
        seg = segmentation.segment_submission(db, key, sub, provider=Fake(seg_fail=True), force=True)
        assert seg["error"] and segmentation.pages_for(seg, "q1") == (None, "splitting by question failed")
        assert segmentation.current(sub, key) is None  # tried again next time


def test_segmentation_by_embeddings(settings, monkeypatch):
    from app.grading import embeddings
    from tests.test_representative import FakeEmbedder

    class Emb(FakeEmbedder):
        def embed(self, item):
            if item.text is not None:
                return [1, 0, 0, 0] if "Question 1" in item.text else [0, 1, 0, 0]
            return {1: [1, 0.05, 0, 0], 2: [0.05, 1, 0, 0], 3: [1, 1, 0, 0]}.get(ink(item.image), [0, 0, 1, 0])

    monkeypatch.setattr(settings, "segment_method", "embedding")
    kid = _key("mq-s2", ref_marks=None)
    _sub("mq-s2", "mq-b", marks=(1, 2, 3))
    with SessionLocal() as db:
        key, sub = db.get(AnswerKey, kid), db.get(Submission, "mq-b")
        emb = Emb()
        embeddings.embed_submission(db, sub, emb)
        seg = segmentation.segment_submission(db, key, sub, embedder=emb)
        assert seg["pages"]["1"] == {"q": ["q1"], "c": "high"} and seg["pages"]["2"]["q"] == ["q2"]
        assert sorted(seg["pages"]["3"]["q"]) == ["q1", "q2"] and seg["pages"]["3"]["c"] == "low"  # unsure: both


# ---------- grading one question at a time ----------

def test_grade_submission_by_question():
    kid = _key("mq-g1", ref_marks=(1, 2))
    _sub("mq-g1", "mq-c", marks=(1, 2, None))
    with SessionLocal() as db:
        key, sub = db.get(AnswerKey, kid), db.get(Submission, "mq-c")
        fake = Fake()
        references.index_key(db, key, provider=fake)
        fake.calls.clear()
        g = per_question.grade_submission(db, key, sub, provider=fake)
        grades = [c for c in fake.calls if c[0] == "grade"]
        assert [c[1] for c in grades] == [["c1"], ["c2", "c3"]]
        assert [c[3] for c in grades] == [[1], [2]]  # each question saw only its own student page
        assert all(len(c[2]) == 1 for c in grades)  # and only its own reference page
        assert g.score == 5 and g.grading_mode == "individual" and g.approved
        assert [p["question_id"] for p in g.parts] == ["q1", "q2"] and g.parts[1]["score"] == 3
        assert g.parts[0]["pages"]["pages"] == [1]
        assert db.query(QuestionGrade).filter_by(submission_id="mq-c").count() == 2


def test_nothing_found_on_chosen_pages_is_graded_again_with_every_page():
    kid = _key("mq-g2", ref_marks=None)
    _sub("mq-g2", "mq-d", marks=None, text="Q1. F = ma\nQ2. nothing here")
    with SessionLocal() as db:
        key, sub = db.get(AnswerKey, kid), db.get(Submission, "mq-d")
        fake = Fake()
        g = per_question.grade_submission(db, key, sub, provider=fake)
        # typed only: q2's part says "nothing here" → not_attempted, but there were no pages
        # held back, so there's nothing to retry with
        assert g.score == 2 and len([c for c in fake.calls if c[0] == "grade"]) == 2


def test_not_turned_in_is_zero_per_question_without_model():
    kid = _key("mq-g3", ref_marks=None)
    _sub("mq-g3", "mq-e", marks=None, status="no_response")
    with SessionLocal() as db:
        g = per_question.grade_submission(db, db.get(AnswerKey, kid), db.get(Submission, "mq-e"), provider=Fake())
        assert g.score == 0 and len(g.parts) == 2


# ---------- similar answers per question ----------

def test_groups_and_reuse_per_question(settings, monkeypatch):
    from app.grading import embeddings
    from tests.test_representative import FakeEmbedder

    class Emb(FakeEmbedder):
        def embed(self, item):
            return [0.3, 0.3, 0.3, 0.3] if item.text is not None else \
                {1: [1, 0, 0, 0], 2: [0, 1, 0, 0]}.get(ink(item.image), [0, 0, 1, 0])

    monkeypatch.setattr(settings, "representative_grading", "on")
    monkeypatch.setattr(settings, "cluster_similarity", 0.9)
    kid = _key("mq-g4", ref_marks=None)
    for sid in ("mq-m1", "mq-m2", "mq-m3"):
        _sub("mq-g4", sid, marks=(1, 2))
    with SessionLocal() as db:
        key, fake, emb = db.get(AnswerKey, kid), Fake(), Emb()
        for sid in ("mq-m1", "mq-m2", "mq-m3"):
            sub = db.get(Submission, sid)
            embeddings.embed_submission(db, sub, emb)
            segmentation.segment_submission(db, key, sub, provider=fake)
        run = clustering.cluster_assignment(db, "mq-g4", key, emb.model, emb.dims, question_id="q2")
        assert run.question_id == "q2" and len(run.clusters) == 1 and len(run.clusters[0]["members"]) == 3
        fake.calls.clear()
        done = representative.grade_cluster(db, key, run, run.clusters[0], provider=fake, mode="on")
        assert done == {"reused": 2, "individual": 0, "skipped": 0}
        assert [c[1] for c in fake.calls if c[0] == "grade"] == [["c2", "c3"]]  # one full grade of q2
        assert [c[1] for c in fake.calls if c[0] == "verify"] == [["c2", "c3"]] * 2
        assert db.query(Grade).filter(Grade.submission_id.in_(["mq-m1", "mq-m2", "mq-m3"])).count() == 0  # q1 still to do
        for sid in ("mq-m1", "mq-m2", "mq-m3"):
            g = per_question.grade_submission(db, key, db.get(Submission, sid), provider=fake, skip_clustered=True)
            assert g.score == 5
        modes = {g.submission_id: g.grading_mode for g in db.query(Grade).filter(Grade.submission_id.in_(["mq-m1", "mq-m2", "mq-m3"]))}
        rep = run.clusters[0]["medoid"]
        assert modes[rep] == "mixed" and sorted(m for s, m in modes.items() if s != rep) == ["mixed", "mixed"]
        reused = db.query(Grade).filter(Grade.submission_id != rep, Grade.submission_id.in_(["mq-m1", "mq-m2", "mq-m3"])).first()
        assert [p["grading_mode"] for p in reused.parts] == ["individual", "verified_reuse"]


def test_batch_grading_multi_question_queues_jobs(settings, monkeypatch):
    monkeypatch.setattr(settings, "representative_grading", "on")
    kid = _key("mq-g5", ref_marks=None)
    for sid in ("mq-n1", "mq-n2"):
        _sub("mq-g5", sid, marks=(1, 2))
    with SessionLocal() as db:
        db.add(ClusterRun(coursework_id="mq-g5", answer_key_id=kid, embedding_model="x", preprocessing_version="p",
                          method="threshold", threshold=0.9, question_id="q1",
                          clusters=[{"cluster_id": "c0", "medoid": "mq-n1", "members": [
                              {"submission_id": "mq-n1", "similarity": 1}, {"submission_id": "mq-n2", "similarity": 0.95}]}],
                          outliers=[]))
        u = db.query(User).filter_by(email="mq@example.com").one_or_none() or User(email="mq@example.com", encrypted_token="")
        db.add(u)
        db.commit()
        uid = u.id
    app.dependency_overrides[current_user] = lambda: SessionLocal().get(User, uid)
    try:
        r = TestClient(app).post("/grades/batch", json={"coursework_id": "mq-g5"})
        assert r.status_code == 202, r.text
        with SessionLocal() as db:
            jobs = db.query(Job).filter(Job.ref == "mq-g5", Job.kind.in_(["grade", "grade_cluster"])).all()
            assert sorted(j.kind for j in jobs) == ["grade", "grade", "grade_cluster"]
            assert all(j.payload["skip_clustered"] for j in jobs if j.kind == "grade")
            for j in jobs:
                j.status = "cancelled"
            db.commit()
    finally:
        app.dependency_overrides.pop(current_user, None)


# ---------- the connector ----------

def test_connector_per_question(monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    from app.claude_app import mcp_server

    kid = _key("mq-m1", ref_marks=(1, 2))
    _sub("mq-m1", "mq-p1", marks=(1, 2, None), text="")
    with SessionLocal() as db:
        key, sub = db.get(AnswerKey, kid), db.get(Submission, "mq-p1")
        fake = Fake()
        references.index_key(db, key, provider=fake)
        segmentation.segment_submission(db, key, sub, provider=fake)
        u = db.query(User).filter_by(email="mq@example.com").one_or_none() or User(email="mq@example.com", encrypted_token="")
        db.add(u)
        db.commit()
        uid = u.id
    token = mcp_server._user_id.set(uid)
    try:
        overview = mcp_server.get_answer_key("mq-m1")
        assert not any(isinstance(x, mcp_server.Image) for x in overview)
        assert any("question_id=q2" in x for x in overview if isinstance(x, str))
        k1 = mcp_server.get_answer_key("mq-m1", question_id="q1")
        assert sum(isinstance(x, mcp_server.Image) for x in k1) == 1 and any("id=c1 " in x for x in k1 if isinstance(x, str))
        assert not any("id=c2 " in x for x in k1 if isinstance(x, str))

        r1 = mcp_server.read_submission("mq-p1", question_id="q1")
        assert sum(isinstance(x, mcp_server.Image) for x in r1) == 1 and "[page 1]" in r1
        full = mcp_server.read_submission("mq-p1")
        assert sum(isinstance(x, mcp_server.Image) for x in full) == 3

        crit = lambda i, a: CriterionResult(criterion_id=i, awarded=a, source="rubric", match="equivalent",  # noqa: E731
                                            evidence="x", reason="y", needs_review=False)
        with pytest.raises(ToolError, match="invented"):
            mcp_server.save_grade("mq-p1", [crit("c1", 2), crit("c2", 2)], question_id="q1")
        r = mcp_server.save_grade("mq-p1", [crit("c1", 2)], "Good law.", question_id="q1")
        assert r["questions_left"] == ["q2"] and "grade" not in r
        r = mcp_server.save_grade("mq-p1", [crit("c2", 2), crit("c3", 0)], "Units?", question_id="q2")
        assert r["questions_left"] == [] and r["grade"]["score"] == 4
        subs = mcp_server.list_submissions("mq-m1")
        assert subs["submissions"][0]["questions_graded"] == ["q1", "q2"]
        with SessionLocal() as db:
            g = db.query(Grade).filter_by(submission_id="mq-p1").one()
            assert g.feedback == "Q1: Good law.\nQ2: Units?" and g.model == "Claude (Claude app)"
        with pytest.raises(ToolError, match="No question"):
            mcp_server.read_submission("mq-p1", question_id="q9")
    finally:
        mcp_server._user_id.reset(token)


def test_question_graded_again_with_every_page_when_its_pages_show_nothing():
    class Misread(Fake):
        """Sees nothing for q2 on the chosen pages; finds it when shown the whole file."""

        def __call__(self, shared, student):
            res = super().__call__(shared, student)
            if any(c.criterion_id == "c2" for c in res.criteria) and not any("file" in p for p in student):
                return ScoreResult(criteria=[c.model_copy(update={"awarded": 0, "match": "not_attempted"}) for c in res.criteria])
            return res

    kid = _key("mq-g6", ref_marks=None)
    _sub("mq-g6", "mq-f", marks=(1, 2))
    with SessionLocal() as db:
        key, sub = db.get(AnswerKey, kid), db.get(Submission, "mq-f")
        fake = Misread()
        g = per_question.grade_submission(db, key, sub, provider=fake)
        q2_calls = [c for c in fake.calls if c[0] == "grade" and c[1] == ["c2", "c3"]]
        assert [c[3] for c in q2_calls][0] == [2] and isinstance(q2_calls[1][3][0], str)  # page 2, then the file
        assert g.score == 5 and g.parts[1]["pages"]["retried_with_every_page"]
        qg = db.query(QuestionGrade).filter_by(submission_id="mq-f", question_id="q2").one()
        assert qg.usage["calls"] == 2  # both calls counted
