"""Splitting a submission by question (assignments with several questions).

Which pages answer which question is decided once per submission and answer key:
- typed answers are split at the question labels ("Q1", "1.", "Question 2", ...);
- pages are matched with a cheap model call on small page images (SEGMENT_METHOD=llm),
  or, with no grading API (Claude app mode), by comparing page embeddings with the
  questions' embeddings (SEGMENT_METHOD=embedding).

Safety: a question with no page found, a failed call, or no splitting at all means that
question is graded with *every* page. A page the model is unsure about goes to every
question it might belong to. Splitting can only leave out pages it is sure about.
"""

from __future__ import annotations

import hashlib
import logging

import numpy as np
from sqlalchemy.orm import Session

from app.config import get_settings
from app.grading.questions import label, questions_of, split_text
from app.models import ReferenceChunk, Submission, SubmissionEmbedding
from app.schemas import SegmentResult

log = logging.getLogger("segmentation")
SEGMENT_VERSION = "s1"
MARGIN = 0.03  # embedding method: best question must beat the next by this much to be "sure"


def method() -> str:
    st = get_settings()
    m = st.segment_method.lower()
    if m == "auto":
        return "llm" if st.llm_provider.lower() in ("gemini", "claude") else "embedding"
    return m


def _hash(sub: Submission, key) -> str:
    h = hashlib.sha256(f"{SEGMENT_VERSION}|{key.id}|{method()}|{sub.text or ''}".encode())
    for p in sub.file_paths or []:
        h.update(p.encode())
    return h.hexdigest()


def current(sub: Submission, key) -> dict | None:
    seg = sub.segments
    # a failed split is tried again next time
    return seg if seg and seg.get("hash") == _hash(sub, key) and not seg.get("error") else None


# ---------- matching pages to questions ----------

def _clean(result: SegmentResult, pages: list[int], qids: list[str]) -> dict[int, dict]:
    known = set(qids)
    got = {p.page: p for p in result.pages if p.page in pages}
    out = {}
    for n in pages:
        p = got.get(n)
        if p is None:
            out[n] = {"q": list(qids), "c": "low"}  # no answer for this page: every question
            continue
        q = [x for x in dict.fromkeys(p.question_ids) if x in known]
        if p.question_ids and not q:
            q, conf = list(qids), "low"  # only unknown ids: don't trust it
        else:
            conf = p.confidence
        out[n] = {"q": q, "c": conf}
    return out


def match_pages_llm(questions: list[dict], rubric: list[dict], images: list[tuple[int, bytes]], provider):
    """{page: {"q": [question ids], "c": "high"|"low"}} and the call's usage."""
    from app.grading.prompts import render_questions
    from app.grading.usage import Usage

    shared = [{"text": render_questions(questions, rubric)}]
    student: list = []
    for n, jpeg in images:
        student += [{"text": f"[page {n}]"}, {"bytes": jpeg, "mime": "image/jpeg"}]
    result = provider.segment(shared, student)
    return _clean(result, [n for n, _ in images], [q["id"] for q in questions]), getattr(provider, "last_usage", Usage())


def question_vectors(db: Session, key, embedder) -> dict[str, list[float]]:
    """One vector per question (its text, reference answer and criteria), cached."""
    from app.grading.embeddings import Item, _normalise

    qs = questions_of(key)
    rows = {r.question_ids[0]: r for r in db.query(ReferenceChunk).filter_by(
        answer_key_id=key.id, kind="question", embedding_model=f"{embedder.model}:{embedder.dims}")}
    out = {}
    for q in qs:
        if q["id"] not in rows:
            crit = "; ".join(r["criterion"] for r in key.rubric if r.get("question_id") == q["id"])
            text = f"Question {label(q)}: {q.get('text', '')}\nAnswer: {q.get('reference_answer', '')}\nMarks for: {crit}"
            rows[q["id"]] = ReferenceChunk(answer_key_id=key.id, kind="question", question_ids=[q["id"]],
                                           embedding_model=f"{embedder.model}:{embedder.dims}",
                                           vector=_normalise(embedder.embed(Item(text=text))))
            db.add(rows[q["id"]])
        out[q["id"]] = rows[q["id"]].vector
    db.commit()
    return out


def match_by_vectors(page_vecs: dict[int, list[float]], qvecs: dict[str, list[float]]) -> dict[int, dict]:
    ids = list(qvecs)
    Q = np.array([qvecs[i] for i in ids], dtype=float)
    out = {}
    for n, v in page_vecs.items():
        if not v:
            out[n] = {"q": [], "c": "high"}  # blank page
            continue
        s = Q @ np.array(v, dtype=float)
        order = np.argsort(-s)
        best = float(s[order[0]])
        close = [ids[i] for i in order if best - float(s[i]) < MARGIN]
        gap = best - float(s[order[1]]) if len(order) > 1 else 1.0
        out[n] = {"q": close, "c": "high" if len(close) == 1 and gap >= 2 * MARGIN else "low"}
    return out


def _page_vectors(db: Session, sub: Submission, model: str, dims: int) -> dict[int, list[float]]:
    from app.grading.embeddings import PREPROCESSING_VERSION

    rows = db.query(SubmissionEmbedding).filter(
        SubmissionEmbedding.submission_id == sub.id, SubmissionEmbedding.page_number >= 1,
        SubmissionEmbedding.embedding_model == model, SubmissionEmbedding.dims == dims,
        SubmissionEmbedding.preprocessing_version == PREPROCESSING_VERSION,
        SubmissionEmbedding.source_type == "student_answer")
    return {r.page_number: r.vector for r in rows}


# ---------- one submission ----------

def segment_submission(db: Session, key, sub: Submission, provider=None, embedder=None, force: bool = False) -> dict | None:
    """Split a submission by question and store it on the submission. Returns None for
    one-question keys. Never raises for a model or embedding failure: the result then says
    "not split" and every question is graded with every page."""
    from app.grading.embeddings import MAX_PAGES
    from app.grading.usage import record
    from app.submissions.files import is_blank, submission_pages

    qs = questions_of(key)
    if not qs:
        return None
    if not force and (seg := current(sub, key)):
        return seg
    st = get_settings()
    text_parts, text_missing = split_text(sub.text or "", qs)
    seg = {"hash": _hash(sub, key), "key_id": key.id, "method": method(), "text": text_parts,
           "text_missing": text_missing, "pages": {}, "page_count": 0, "error": None}
    try:
        pages = submission_pages(sub.file_paths or [], max_side=st.segment_side, max_pages=MAX_PAGES)
        seg["page_count"] = len(pages)
        blank = {n for n, _, jpeg, _, _ in pages if is_blank(jpeg)}
        todo = [(n, jpeg) for n, _, jpeg, _, _ in pages if n not in blank]
        found: dict[int, dict] = {n: {"q": [], "c": "high"} for n in blank}
        if todo and seg["method"] == "llm":
            from app.grading.providers import get_provider
            got, used = match_pages_llm(qs, key.rubric, todo, provider or get_provider())
            found |= got
            if used.calls:
                record(db, sub.coursework_id, "segment", used, sub.id)
        elif todo:
            from app.grading.embeddings import get_embedder
            embedder = embedder or get_embedder()
            vecs = _page_vectors(db, sub, embedder.model, embedder.dims)
            if any(n not in vecs for n, _ in todo):
                raise RuntimeError("pages aren't embedded yet")
            found |= match_by_vectors({n: vecs[n] for n, _ in todo}, question_vectors(db, key, embedder))
        seg["pages"] = {str(n): v for n, v in sorted(found.items())}
    except Exception as e:  # noqa: BLE001  (fall back to every page, never fail grading)
        from app.grading.embeddings import EmbeddingRateLimited
        from app.grading.providers import RateLimited
        if isinstance(e, (RateLimited, EmbeddingRateLimited)):
            raise  # the job waits and tries again
        log.warning("couldn't split submission %s by question: %s", sub.id, e)
        seg["error"] = str(e)[:300]
        seg["pages"] = {}
    sub.segments = seg
    db.commit()
    return seg


def pages_for(seg: dict | None, question_id: str) -> tuple[list[int] | None, str]:
    """(pages to show for this question, or None for every page; why)."""
    if not seg:
        return None, "the answer wasn't split by question"
    if seg.get("error"):
        return None, "splitting by question failed"
    if not seg.get("page_count"):
        return [], "typed answer only"
    pages = [int(n) for n, v in seg["pages"].items() if question_id in v["q"]]
    if not pages:
        return None, "no page was matched to this question"
    return sorted(pages), "pages matched to this question"


def text_for(seg: dict | None, question_id: str, full_text: str) -> str:
    if not seg:
        return full_text or ""
    return seg.get("text", {}).get(question_id, full_text or "")
