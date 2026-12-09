"""Retrieval of reference material (the brief's section 5: RAG over the answer key).

Indexing, once per answer-key version (job `index_key`, run when the key is saved):
- every page of every reference file is rendered, stored and checked for blankness;
- each page is tagged with the question(s) and the rubric criteria it gives reference
  material for: by a cheap model call on small page images (SEGMENT_METHOD=llm), or by
  comparing the page's embedding with each criterion's (embedding). Files the teacher
  attached to one question keep that question;
- pages and criteria are embedded when embeddings are available, for ranking.

Retrieval, at grading time, for one question (or the whole key):
1. filter: this answer key's pages for this question (metadata before vectors);
2. per rubric criterion, rank the pages tagged with it by similarity to the query and keep
   the top RAG_TOP_K. The query is the criterion itself (RAG_QUERY=criterion, default) or the
   student's answer (RAG_QUERY=answer, API modes);
3. keep pages whose tagging is uncertain; then apply REFERENCE_TOKEN_BUDGET if set.

Why the criterion is the default query: the selection is then the same for every student,
so Claude's prompt cache covers it and, in the Claude app, the reference pages are read
once per chat. Ranking by each student's answer (as the brief sketches) changes the
selection per student, which re-sends reference pages for every student: more tokens unless
the reference material is much larger than what each student needs.

Safety: the rubric decides marks; reference pages are evidence. Anything not indexed yet,
failed tagging, or a criterion with no tagged page falls back to sending more, never less.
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
MARGIN = 0.03  # embedding tagging: criteria within this of the best count too


def wanted(key: AnswerKey) -> bool:
    """Is an index worth building for this key?"""
    if not key.diagram_paths:
        return False
    st = get_settings()
    return bool(questions_of(key)) or st.rag_top_k > 0 or st.reference_token_budget > 0


def pages(db: Session, key_id: int) -> list[ReferenceChunk]:
    return (db.query(ReferenceChunk).filter_by(answer_key_id=key_id, kind="page")
            .order_by(ReferenceChunk.file_index, ReferenceChunk.page).all())


def indexing(db: Session, key: AnswerKey) -> bool:
    """An index job for this key is waiting or running."""
    return db.query(Job).filter(Job.kind == "index_key", Job.ref == str(key.id),
                                Job.status.in_(["queued", "running"])).first() is not None


def ensure_index(db: Session, key: AnswerKey | None, user_id: int | None = None) -> str:
    """Queue indexing for a key that needs it (keys saved before indexing existed).
    Returns "ready", "indexing" or "not needed"."""
    from app import workqueue

    if key is None or not wanted(key):
        return "not needed"
    if pages(db, key.id):
        return "ready"
    if not indexing(db, key):
        db.add(Job(kind="index_key", ref=str(key.id), label="answer key", user_id=user_id, payload={"key_id": key.id}))
        db.commit()
        workqueue.notify()
    return "indexing"


# ---------- indexing ----------

def tag_pages_llm(key: AnswerKey, images: list[tuple[int, bytes]], provider):
    """{page: {"q": [...], "crit": [...], "c": conf}} for reference pages, and usage."""
    from app.grading.prompts import render_reference_tagging
    from app.grading.usage import Usage

    qs = questions_of(key)
    shared = [{"text": render_reference_tagging(key.question, qs, key.rubric)}]
    student: list = []
    for n, jpeg in images:
        student += [{"text": f"[page {n}]"}, {"bytes": jpeg, "mime": "image/jpeg"}]
    result = provider.tag_reference(shared, student)
    qids, cids = {q["id"] for q in qs}, {r["id"] for r in key.rubric}
    got = {p.page: p for p in result.pages}
    out = {}
    for n, _ in images:
        p = got.get(n)
        if p is None:
            out[n] = {"q": [], "crit": [], "c": "low"}
            continue
        crit = [c for c in dict.fromkeys(p.criterion_ids) if c in cids]
        q = [x for x in dict.fromkeys(p.question_ids) if x in qids]
        q += [r["question_id"] for r in key.rubric if r["id"] in crit and r.get("question_id") and r["question_id"] not in q]
        out[n] = {"q": q, "crit": crit, "c": p.confidence if (crit or not p.criterion_ids) else "low"}
    return out, getattr(provider, "last_usage", Usage())


def criterion_vectors(db: Session, key: AnswerKey, embedder) -> dict[str, list[float]]:
    """One vector per rubric criterion (its text, its question and reference answer), cached."""
    from app.grading.embeddings import Item, _normalise

    space = f"{embedder.model}:{embedder.dims}"
    rows = {r.criterion_ids[0]: r for r in db.query(ReferenceChunk).filter_by(
        answer_key_id=key.id, kind="criterion", embedding_model=space) if r.criterion_ids}
    qs = {q["id"]: q for q in questions_of(key)}
    out = {}
    for r in key.rubric:
        if r["id"] not in rows:
            q = qs.get(r.get("question_id") or "", {})
            text = (f"Marks for: {r['criterion']}\nQuestion: {q.get('text') or key.question}\n"
                    f"Reference answer: {q.get('reference_answer') or key.reference_answer}")
            rows[r["id"]] = ReferenceChunk(answer_key_id=key.id, kind="criterion", criterion_ids=[r["id"]],
                                           question_ids=[r["question_id"]] if r.get("question_id") else [],
                                           embedding_model=space, vector=_normalise(embedder.embed(Item(text=text))))
            db.add(rows[r["id"]])
        out[r["id"]] = rows[r["id"]].vector
    db.commit()
    return out


def tag_by_vectors(key: AnswerKey, page_vecs: dict[int, list[float]], cvecs: dict[str, list[float]]) -> dict[int, dict]:
    ids = list(cvecs)
    C = np.array([cvecs[i] for i in ids], dtype=float)
    qid_of = {r["id"]: r.get("question_id") for r in key.rubric}
    out = {}
    for n, v in page_vecs.items():
        s = C @ np.array(v, dtype=float)
        best = float(s.max())
        crit = [ids[i] for i in np.argsort(-s) if best - float(s[i]) < MARGIN]
        q = list(dict.fromkeys(qid_of[c] for c in crit if qid_of.get(c)))
        out[n] = {"q": q, "crit": crit, "c": "high" if len(crit) == 1 else "low"}
    return out


def index_key(db: Session, key: AnswerKey, provider=None, embedder=None) -> list[ReferenceChunk]:
    """Render, store, tag and (when possible) embed the key's reference pages. Replaces
    any earlier index of this key."""
    from app.grading.segmentation import method
    from app.grading.usage import record
    from app.storage import store
    from app.storage_admin import remember_size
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
            remember_size(db, stored, len(jpeg))
            c = ReferenceChunk(answer_key_id=key.id, kind="page", file_index=fi, page=pi, path=stored,
                               width=w, height=h, blank=is_blank(jpeg), question_ids=[], criterion_ids=[],
                               tagged_by="untagged", confidence="low")
            if path in by_teacher:
                c.question_ids = [by_teacher[path]]
            chunks.append(c)
            if not c.blank:
                small[len(chunks) - 1] = page_images_small(jpeg, st.segment_side)
    db.add_all(chunks)
    db.commit()

    # embeddings, for tagging (embedding method) and ranking; optional
    space, cvecs = "", {}
    try:
        if small:
            from app.grading.embeddings import Item, _normalise, get_embedder
            embedder = embedder or get_embedder()
            space = f"{embedder.model}:{embedder.dims}"
            for i in small:
                chunks[i].vector, chunks[i].embedding_model = _normalise(embedder.embed(Item(image=small[i]))), space
            cvecs = criterion_vectors(db, key, embedder)
            if qs:
                from app.grading.segmentation import question_vectors
                question_vectors(db, key, embedder)
            db.commit()
    except Exception as e:  # noqa: BLE001  no embeddings: tag with the model, rank by page order
        from app.grading.embeddings import EmbeddingRateLimited
        if isinstance(e, EmbeddingRateLimited):
            raise
        log.warning("no embeddings for the reference pages of key %s: %s", key.id, e)
        space = ""
        for c in chunks:
            c.vector, c.embedding_model = [], ""
        db.commit()

    if small:
        how = method()
        try:
            order = list(small)
            if how == "llm":
                from app.grading.providers import get_provider
                found, used = tag_pages_llm(key, [(i + 1, small[i]) for i in order], provider or get_provider())
                if used.calls:
                    record(db, key.coursework_id, "index_reference", used)
                tags = {i: found[i + 1] for i in order}
            elif space:
                tags = tag_by_vectors(key, {i: chunks[i].vector for i in order}, cvecs)
            else:
                raise RuntimeError("no model and no embeddings to tag reference pages with")
            for i, t in tags.items():
                c = chunks[i]
                if c.question_ids:  # the teacher's question wins; keep its criteria only
                    own = {r["id"] for r in key.rubric if r.get("question_id") == c.question_ids[0]}
                    c.criterion_ids = [x for x in t["crit"] if x in own]
                    c.confidence = t["c"] if c.criterion_ids else "low"
                    c.tagged_by = "teacher"
                else:
                    c.question_ids, c.criterion_ids, c.confidence, c.tagged_by = t["q"], t["crit"], t["c"], how
        except Exception as e:  # noqa: BLE001  untagged pages go everywhere
            from app.grading.providers import RateLimited
            if isinstance(e, RateLimited):
                raise
            log.warning("couldn't tag reference pages of key %s: %s", key.id, e)
            for i in small:
                chunks[i].criterion_ids, chunks[i].confidence = [], "low"
                chunks[i].tagged_by = "teacher" if chunks[i].question_ids else "failed"
        db.commit()
    return chunks


def page_images_small(jpeg: bytes, side: int) -> bytes:
    import io

    from PIL import Image

    from app.submissions.files import _jpeg
    with Image.open(io.BytesIO(jpeg)) as im:
        im.thumbnail((side, side))
        return _jpeg(im)[0]


# ---------- retrieval ----------

def _vec_rows(db: Session, key: AnswerKey, kind: str, space: str) -> list[ReferenceChunk]:
    return db.query(ReferenceChunk).filter_by(answer_key_id=key.id, kind=kind, embedding_model=space).all()


def _question_text_vector(db: Session, key: AnswerKey, question_id: str | None, space: str) -> list[float] | None:
    if question_id:
        row = next((r for r in _vec_rows(db, key, "question", space) if r.question_ids == [question_id]), None)
        return row.vector if row else None
    vecs = [r.vector for r in _vec_rows(db, key, "criterion", space)]
    if not vecs:
        return None
    m = np.mean(np.array(vecs, dtype=float), axis=0)
    return list(m / (np.linalg.norm(m) or 1))


def _uncertain(c: ReferenceChunk) -> bool:
    return c.confidence == "low" or c.tagged_by in ("failed", "untagged")


def _for_question(live: list[ReferenceChunk], question_id: str | None) -> list[ReferenceChunk]:
    """Metadata filter: this question's pages, and pages whose tagging is uncertain.
    Pages confidently tagged with nothing (cover pages, unrelated material) are left out."""
    if question_id:
        return [c for c in live if question_id in c.question_ids or (not c.question_ids and _uncertain(c))]
    return [c for c in live if c.criterion_ids or c.question_ids or _uncertain(c)]


def select(db: Session, key: AnswerKey, question_id: str | None = None,
           query: tuple[list[float], str] | None = None) -> tuple[list[ReferenceChunk] | None, dict]:
    """The reference pages to send for one question (or the whole key). query: (vector,
    embedding space) of the student's answer, used when RAG_QUERY=answer. (None, info)
    means "not indexed: use every reference file"."""
    st = get_settings()
    chunks = pages(db, key.id)
    if not chunks:
        return None, {"fallback": "not indexed"}
    cands = _for_question([c for c in chunks if not c.blank], question_id)
    info: dict = {"of": len(chunks), "dropped_for_budget": 0, "query": "criterion", "per_criterion": {}}
    criteria = [r for r in key.rubric if not question_id or r.get("question_id") == question_id]
    k = st.rag_top_k
    if k > 0 and len(cands) > k and any(c.criterion_ids for c in cands):
        space = next((c.embedding_model for c in cands if c.vector), "")
        cvecs = {r.criterion_ids[0]: r.vector for r in _vec_rows(db, key, "criterion", space) if r.criterion_ids} if space else {}
        qvec = None
        if st.rag_query == "answer" and query and query[1] == space:
            qvec, info["query"] = query[0], "answer"
        keep: set[int] = set()
        for r in criteria:
            pool = [c for c in cands if r["id"] in c.criterion_ids]
            target = qvec if qvec is not None else cvecs.get(r["id"])
            if target is not None:
                pool.sort(key=lambda c: -float(np.dot(c.vector, target)) if c.vector else 1.0)
            top = pool[:k]
            info["per_criterion"][r["id"]] = [f"{c.file_index}.{c.page}" for c in top]
            keep |= {id(c) for c in top}
        keep |= {id(c) for c in cands if not c.criterion_ids and _uncertain(c)}
        cands = [c for c in cands if id(c) in keep]
    budget = st.reference_token_budget
    cost = lambda c: image_tokens(c.width, c.height)  # noqa: E731
    if budget > 0 and sum(cost(c) for c in cands) > budget:
        space = next((c.embedding_model for c in cands if c.vector), "")
        qv = _question_text_vector(db, key, question_id, space) if space else None
        if qv is not None:
            fixed = [c for c in cands if c.tagged_by == "teacher"]
            rest = sorted((c for c in cands if c not in fixed and c.vector), key=lambda c: -float(np.dot(c.vector, qv)))
            rest += [c for c in cands if c not in fixed and not c.vector]
            chosen, used = list(fixed), sum(cost(c) for c in fixed)
            for c in rest:
                if used + cost(c) <= budget:
                    chosen.append(c)
                    used += cost(c)
            info["dropped_for_budget"] = len(cands) - len(chosen)
            cands = [c for c in chunks if c in chosen]
    info["pages"] = len(cands)
    info["tokens"] = sum(cost(c) for c in cands)
    return cands, info


def reference_parts(db: Session, key: AnswerKey, question_id: str | None = None,
                    query: tuple[list[float], str] | None = None) -> tuple[list[dict], dict]:
    """Model input for the reference material: [{"text"}, {"file"}...]."""
    chosen, info = select(db, key, question_id, query)
    if chosen is None:
        out = []
        for i, p in enumerate(key.diagram_paths, 1):
            out += [{"text": f"[reference file {i}]"}, {"file": p}]
        return out, info
    out = []
    for c in chosen:
        crit = f" (for: {', '.join(c.criterion_ids)})" if c.criterion_ids else ""
        out += [{"text": f"[reference file {c.file_index}, page {c.page}{crit}]"}, {"file": c.path}]
    if len(chosen) < info["of"]:
        out.append({"text": f"(Only the reference pages relevant to the rubric are shown: {len(chosen)} of {info['of']}. "
                            "They are examples, not the only acceptable answers.)"})
    return out, info


def answer_query(db: Session, key: AnswerKey, sub, question_id: str | None = None) -> tuple[list[float], str] | None:
    """The student's answer as a retrieval query (RAG_QUERY=answer), if it is embedded."""
    st = get_settings()
    if st.rag_query != "answer":
        return None
    from app.grading.embeddings import question_vectors_of, submission_vectors
    space = f"{st.embedding_model}:{st.embedding_dims}"
    if question_id:
        vecs, _ = question_vectors_of(db, sub.coursework_id, key, question_id, st.embedding_model, st.embedding_dims)
    else:
        vecs = submission_vectors(db, sub.coursework_id, st.embedding_model, st.embedding_dims)
    v = vecs.get(sub.id)
    return (v, space) if v else None


def grading_parts(db: Session, key: AnswerKey, sub) -> tuple[list[dict], list[dict]]:
    """(shared, student) for grading a one-question submission, with retrieved references."""
    from app.grading.grader import build_parts

    shared, student = build_parts(key, sub)
    refs, _ = reference_parts(db, key, None, answer_query(db, key, sub))
    return shared[:1] + refs, student
