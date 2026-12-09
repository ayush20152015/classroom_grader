"""Retrieving only the reference material a question needs (RAG over the answer key).

When an answer key is saved, its reference files are split into page images and each
page is tagged with the question(s) it belongs to:
- files the teacher attached to one question are tagged by the teacher;
- other files are tagged by the cheap page-matching call (or embeddings), as for students.
Grading question Q then sends only Q's reference pages (plus pages tied to no single
question, and any page the tagger was unsure about), instead of every reference page for
every question of every student.

The selection depends only on the question, never on the student, so it is identical for
every student: Claude's prompt cache still covers it. Picking pages per student would
break the cache and usually cost more than it saves.

With REFERENCE_TOKEN_BUDGET > 0 and embeddings available, a question's pages beyond the
budget are dropped, least similar to the question first; teacher-tagged pages are kept.

Anything not indexed yet, or any failure, falls back to every reference file, as before.
"""

from __future__ import annotations

import logging

import numpy as np
from sqlalchemy.orm import Session

from app.config import get_settings
from app.grading.questions import questions_of
from app.grading.usage import image_tokens
from app.models import AnswerKey, Job, ReferenceChunk

log = logging.getLogger("references")


def wanted(key: AnswerKey) -> bool:
    """Is an index worth building for this key?"""
    if not key.diagram_paths:
        return False
    return bool(questions_of(key)) or get_settings().reference_token_budget > 0


def pages(db: Session, key_id: int) -> list[ReferenceChunk]:
    return (db.query(ReferenceChunk).filter_by(answer_key_id=key_id, kind="page")
            .order_by(ReferenceChunk.file_index, ReferenceChunk.page).all())


def indexing(db: Session, key: AnswerKey) -> bool:
    """An index job for this key is waiting or running."""
    return db.query(Job).filter(Job.kind == "index_key", Job.ref == str(key.id),
                                Job.status.in_(["queued", "running"])).first() is not None


def index_key(db: Session, key: AnswerKey, provider=None, embedder=None) -> list[ReferenceChunk]:
    """Render, store and tag the key's reference pages. Replaces any earlier index."""
    from app.grading.segmentation import match_by_vectors, match_pages_llm, method, question_vectors
    from app.grading.usage import record
    from app.storage import store
    from app.submissions.files import MAX_SIDE, is_blank, page_images

    st = get_settings()
    db.query(ReferenceChunk).filter_by(answer_key_id=key.id, kind="page").delete()
    qs = questions_of(key)
    by_teacher = key.file_questions or {}
    chunks: list[ReferenceChunk] = []
    small: dict[int, bytes] = {}
    for fi, path in enumerate(key.diagram_paths, 1):
        imgs, _ = page_images(path, max_side=MAX_SIDE, max_pages=st.reference_max_pages)
        for pi, (jpeg, w, h) in enumerate(imgs, 1):
            stored = store().put(f"answer_keys/{key.coursework_id}/pages/{key.id}-{fi}-{pi}.jpg", jpeg)
            c = ReferenceChunk(answer_key_id=key.id, kind="page", file_index=fi, page=pi, path=stored,
                               width=w, height=h, blank=is_blank(jpeg))
            if not qs:
                c.question_ids, c.tagged_by = [], "only_question"
            elif path in by_teacher:
                c.question_ids, c.tagged_by = [by_teacher[path]], "teacher"
            chunks.append(c)
            if qs and path not in by_teacher and not c.blank:
                small[len(chunks) - 1] = page_images_small(jpeg, st.segment_side)
    db.add_all(chunks)
    db.commit()

    if small:  # tag the pages of shared reference files
        try:
            order = list(small)
            if method() == "llm":
                from app.grading.providers import get_provider
                found, used = match_pages_llm(qs, key.rubric, [(i + 1, small[i]) for i in order], provider or get_provider())
                if used.calls:
                    record(db, key.coursework_id, "index_reference", used)
                tags = {i: found[i + 1] for i in order}
            else:
                from app.grading.embeddings import Item, _normalise, get_embedder
                embedder = embedder or get_embedder()
                vecs = {i: _normalise(embedder.embed(Item(image=small[i]))) for i in order}
                for i, v in vecs.items():
                    chunks[i].vector, chunks[i].embedding_model = v, f"{embedder.model}:{embedder.dims}"
                tags = match_by_vectors(vecs, question_vectors(db, key, embedder))
            for i, t in tags.items():
                chunks[i].question_ids, chunks[i].confidence, chunks[i].tagged_by = t["q"], t["c"], method()
        except Exception as e:  # noqa: BLE001  untagged pages go to every question
            log.warning("couldn't tag reference pages of key %s: %s", key.id, e)
            for i in small:
                chunks[i].question_ids, chunks[i].confidence, chunks[i].tagged_by = [], "low", "failed"
        db.commit()

    if st.reference_token_budget > 0:
        _embed_for_budget(db, key, chunks, embedder)
    return chunks


def page_images_small(jpeg: bytes, side: int) -> bytes:
    import io

    from PIL import Image

    from app.submissions.files import _jpeg
    with Image.open(io.BytesIO(jpeg)) as im:
        im.thumbnail((side, side))
        return _jpeg(im)[0]


def _embed_for_budget(db: Session, key: AnswerKey, chunks: list[ReferenceChunk], embedder) -> None:
    try:
        from app.grading.embeddings import Item, _normalise, get_embedder
        embedder = embedder or get_embedder()
        space = f"{embedder.model}:{embedder.dims}"
        for c in chunks:
            if not c.blank and c.embedding_model != space:
                c.vector = _normalise(embedder.embed(Item(image=page_images_small(_read(c.path), get_settings().segment_side))))
                c.embedding_model = space
        if questions_of(key):
            from app.grading.segmentation import question_vectors
            question_vectors(db, key, embedder)
        elif _question_text_vector(db, key, None, space) is None:
            crit = "; ".join(r["criterion"] for r in key.rubric)
            text = f"Question: {key.question}\nAnswer: {key.reference_answer}\nMarks for: {crit}"
            db.add(ReferenceChunk(answer_key_id=key.id, kind="question", question_ids=[WHOLE_KEY],
                                  embedding_model=space, vector=_normalise(embedder.embed(Item(text=text)))))
        db.commit()
    except Exception as e:  # noqa: BLE001  no budget trimming without embeddings
        log.warning("couldn't embed reference pages of key %s: %s", key.id, e)


def _read(path: str) -> bytes:
    from app.submissions.files import read_file
    return read_file(path)[0]


WHOLE_KEY = "_all"  # question_ids of the one-question key's own vector


def _question_text_vector(db: Session, key: AnswerKey, question_id: str | None, space: str) -> list[float] | None:
    rows = db.query(ReferenceChunk).filter_by(answer_key_id=key.id, kind="question", embedding_model=space).all()
    row = next((r for r in rows if r.question_ids == [question_id or WHOLE_KEY]), None)
    return row.vector if row else None


def select(db: Session, key: AnswerKey, question_id: str | None = None) -> tuple[list[ReferenceChunk] | None, dict]:
    """The reference pages for one question (or the whole key). (None, info) means "not
    indexed: use every reference file"."""
    chunks = pages(db, key.id)
    if not chunks:
        return None, {"fallback": "not indexed"}
    live = [c for c in chunks if not c.blank]
    if question_id:
        # this question's pages, plus pages not tied to one question when that isn't certain
        # (untagged, tagging failed, or "low" confidence); confident "no question" pages
        # (cover pages, blank space) are left out
        keep = [c for c in live if question_id in c.question_ids or not c.question_ids
                and (c.confidence == "low" or c.tagged_by in ("failed", "only_question"))]
    else:
        keep = live
    info = {"pages": len(keep), "of": len(chunks), "dropped_for_budget": 0}
    budget = get_settings().reference_token_budget
    cost = lambda c: image_tokens(c.width, c.height)  # noqa: E731
    if budget > 0 and sum(cost(c) for c in keep) > budget:
        space = next((c.embedding_model for c in keep if c.vector), "")
        qv = _question_text_vector(db, key, question_id, space) if space else None
        if qv is not None:
            fixed = [c for c in keep if c.tagged_by == "teacher"]
            rest = sorted((c for c in keep if c not in fixed and c.vector),
                          key=lambda c: -float(np.dot(c.vector, qv)))
            rest += [c for c in keep if c not in fixed and not c.vector]
            chosen, used = list(fixed), sum(cost(c) for c in fixed)
            for c in rest:
                if used + cost(c) <= budget:
                    chosen.append(c)
                    used += cost(c)
            info["dropped_for_budget"] = len(keep) - len(chosen)
            keep = [c for c in chunks if c in chosen]
    info["tokens"] = sum(cost(c) for c in keep)
    return keep, info


def reference_parts(db: Session, key: AnswerKey, question_id: str | None = None) -> tuple[list[dict], dict]:
    """Model input for the reference material of one question: [{"text"}, {"file"}...]."""
    chosen, info = select(db, key, question_id)
    if chosen is None:
        out = []
        for i, p in enumerate(key.diagram_paths, 1):
            out += [{"text": f"[reference file {i}]"}, {"file": p}]
        return out, info
    out = []
    for c in chosen:
        out += [{"text": f"[reference file {c.file_index}, page {c.page}]"}, {"file": c.path}]
    if len(chosen) < info["of"]:
        out.append({"text": f"(Only the reference pages for this question are shown: {len(chosen)} of {info['of']}.)"})
    return out, info
