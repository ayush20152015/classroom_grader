"""Criterion-level retrieval of reference pages (the brief's RAG, section 5) on a
one-question assignment. Models and embeddings are faked."""

import os
import tempfile

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/test.db")
os.environ.setdefault("WORKER_THREADS", "0")
os.environ.setdefault("STORAGE_DIR", tempfile.mkdtemp())

import pytest  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.grading import references  # noqa: E402
from app.grading.usage import Usage  # noqa: E402
from app.models import AnswerKey, Job, Submission, User  # noqa: E402
from app.schemas import CriterionResult, ReferencePage, ReferenceTags, ScoreResult  # noqa: E402
from app.storage import store  # noqa: E402
from tests.test_questions import _pdf, ink  # noqa: E402
from tests.test_representative import FakeEmbedder  # noqa: E402

init_db()

RUBRIC = [{"id": "c1", "criterion": "States Newton's law", "marks": 2},
          {"id": "c2", "criterion": "Computes the acceleration", "marks": 3}]
# reference pages: 1-2 support c1, 3-4 support c2, 5 is a cover page, 6 couldn't be told
INK = [1, 3, 2, 4, 1, 1]
TAGS = {1: (["c1"], "high"), 2: (["c1"], "high"), 3: (["c2"], "high"), 4: (["c2"], "high"),
        5: ([], "high"), 6: ([], "low")}


class Tagger:
    name = "fake"

    def __init__(self):
        self.last_usage, self.calls = Usage(), 0

    def tag_reference(self, shared, student):
        self.calls += 1
        self.last_usage = Usage(50, 5, 0, 0, 1, "fake-small")
        assert "id=" not in shared[0]["text"] and "- c1: States Newton's law" in shared[0]["text"]
        pages = [int(p["text"][6:-1]) for p in student if "text" in p]
        return ReferenceTags(pages=[ReferencePage(page=n, question_ids=[], criterion_ids=TAGS[n][0],
                                                  confidence=TAGS[n][1]) for n in pages])

    def __call__(self, shared, student):
        self.shared = shared
        self.last_usage = Usage(1000, 100, 0, 0, 1, "fake")
        return ScoreResult(criteria=[CriterionResult(criterion_id=r["id"], awarded=r["marks"], source="rubric",
                                                     match="equivalent", evidence="e", reason="r", needs_review=False)
                                     for r in RUBRIC])


class Emb(FakeEmbedder):
    def embed(self, item):
        if item.text is not None:
            return [1, 0, 0, 0] if "law" in item.text else [0, 1, 0, 0]
        return {1: [1, 0, 0, 0], 3: [0.6, 0.8, 0, 0], 2: [0, 1, 0, 0], 4: [0.8, 0.6, 0, 0]}[ink(item.image)]


class NoEmb(FakeEmbedder):
    def embed(self, item):
        raise RuntimeError("no key")


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    st = get_settings()
    for k, v in {"segment_method": "llm", "llm_provider": "gemini", "rag_top_k": 1, "rag_query": "criterion",
                 "reference_token_budget": 0, "representative_grading": "off", "segment_side": 400}.items():
        monkeypatch.setattr(st, k, v)
    return st


def _key(cw):
    with SessionLocal() as db:
        k = AnswerKey(course_id="c", coursework_id=cw, question="A cart problem", reference_answer="a = 4",
                      total_marks=5, rubric=RUBRIC, diagram_paths=[store().put(f"answer_keys/{cw}/ref.pdf", _pdf(INK))])
        db.add(k)
        db.commit()
        return k.id


def _pages(chosen):
    return [c.page for c in chosen]


def test_index_tags_pages_with_criteria():
    kid = _key("rag1")
    with SessionLocal() as db:
        key, t = db.get(AnswerKey, kid), Tagger()
        chunks = references.index_key(db, key, provider=t, embedder=Emb())
        assert t.calls == 1 and [c.criterion_ids for c in chunks] == [TAGS[n][0] for n in range(1, 7)]
        assert all(c.vector for c in chunks)


def test_top_k_per_criterion_ranked_by_criterion():
    kid = _key("rag2")
    with SessionLocal() as db:
        key = db.get(AnswerKey, kid)
        references.index_key(db, key, provider=Tagger(), embedder=Emb())
        chosen, info = references.select(db, key)
        # best page for each criterion, plus the page that couldn't be tagged; the cover page is left out
        assert _pages(chosen) == [1, 3, 6] and info["per_criterion"] == {"c1": ["1.1"], "c2": ["1.3"]}
        parts, _ = references.reference_parts(db, key)
        assert "(for: c1)" in parts[0]["text"] and "3 of 6" in parts[-1]["text"]


def test_rank_by_answer_when_asked(settings, monkeypatch):
    kid = _key("rag3")
    with SessionLocal() as db:
        key = db.get(AnswerKey, kid)
        references.index_key(db, key, provider=Tagger(), embedder=Emb())
        monkeypatch.setattr(settings, "rag_query", "answer")
        chosen, info = references.select(db, key, query=([0.8, 0.6, 0, 0], "fake-embed:4"))
        assert _pages(chosen) == [2, 4, 6] and info["query"] == "answer"
        chosen, info = references.select(db, key, query=([0.8, 0.6, 0, 0], "other-model:4"))
        assert _pages(chosen) == [1, 3, 6] and info["query"] == "criterion"  # other space: not compared


def test_without_embeddings_keeps_first_pages_per_criterion():
    kid = _key("rag4")
    with SessionLocal() as db:
        key = db.get(AnswerKey, kid)
        references.index_key(db, key, provider=Tagger(), embedder=NoEmb())
        chosen, _ = references.select(db, key)
        assert _pages(chosen) == [1, 3, 6]


def test_top_k_zero_sends_every_relevant_page(settings, monkeypatch):
    kid = _key("rag5")
    monkeypatch.setattr(settings, "rag_top_k", 0)
    with SessionLocal() as db:
        key = db.get(AnswerKey, kid)
        references.index_key(db, key, provider=Tagger(), embedder=Emb())
        chosen, _ = references.select(db, key)
        assert _pages(chosen) == [1, 2, 3, 4, 6]


def test_tagging_failure_sends_every_page():
    class Broken(Tagger):
        def tag_reference(self, shared, student):
            raise RuntimeError("down")

    kid = _key("rag6")
    with SessionLocal() as db:
        key = db.get(AnswerKey, kid)
        references.index_key(db, key, provider=Broken(), embedder=NoEmb())
        assert _pages(references.select(db, key)[0]) == [1, 2, 3, 4, 5, 6]


def test_grading_uses_retrieved_pages_and_old_keys_get_indexed():
    from app.grading.router import save_outcome
    from app.grading.grader import grade

    kid = _key("rag7")
    with SessionLocal() as db:
        db.merge(Submission(id="rag7-s", course_id="c", coursework_id="rag7", student_id="s", student_name="S",
                            status="turned_in", text="F = ma, a = 4", file_paths=[], skipped_files=[]))
        db.commit()
        key, sub, t = db.get(AnswerKey, kid), db.get(Submission, "rag7-s"), Tagger()
        # not indexed yet: every reference file, and indexing is queued
        shared, _ = references.grading_parts(db, key, sub)
        assert sum("file" in p for p in shared) == 1 and shared[1]["text"] == "[reference file 1]"
        assert references.ensure_index(db, key) == "indexing"
        assert db.query(Job).filter_by(kind="index_key", ref=str(kid)).count() == 1
        assert references.ensure_index(db, key) == "indexing"  # not queued twice
        db.query(Job).filter_by(kind="index_key").delete()
        db.commit()
        references.index_key(db, key, provider=t, embedder=Emb())
        assert references.ensure_index(db, key) == "ready"
        g = save_outcome(db, key, sub, grade(key, sub, provider=t, parts=references.grading_parts(db, key, sub)))
        assert g.score == 5 and sum("file" in p for p in t.shared) == 3


def test_connector_sends_only_retrieved_pages():
    from app.claude_app import mcp_server

    kid = _key("rag8")
    with SessionLocal() as db:
        references.index_key(db, db.get(AnswerKey, kid), provider=Tagger(), embedder=Emb())
        u = db.query(User).filter_by(email="rag@example.com").one_or_none() or User(email="rag@example.com", encrypted_token="")
        db.add(u)
        db.commit()
        uid = u.id
    token = mcp_server._user_id.set(uid)
    try:
        out = mcp_server.get_answer_key("rag8")
        assert sum(isinstance(x, mcp_server.Image) for x in out) == 3
        assert any("3 of 6" in x for x in out if isinstance(x, str))
    finally:
        mcp_server._user_id.reset(token)
