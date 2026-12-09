"""Embeddings of student answers, for finding likely-similar work (never for grading).

Each page of a submission (and its typed answer) is embedded on its own; the submission's
vector is the normalised mean of its non-blank pages. Vectors are stored with the model,
dimensions, preprocessing version and a content hash, and are only ever compared with
vectors that match all three. Re-embedding happens only when the content, the model or
the preprocessing changes.

The model sits behind a small interface (`Embedder`) so another provider can replace
Gemini without touching clustering or grading.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.orm import Session

from app.config import get_settings
from app.grading.usage import Usage, image_tokens, record, text_tokens
from app.models import Submission, SubmissionEmbedding
from app.submissions.files import is_blank, page_images

# Bump when what goes into an embedding changes (page size, format, text handling).
PREPROCESSING_VERSION = "p1-jpeg768"
EMBED_SIDE = 768
MAX_PAGES = 15
WHOLE = -1  # page_number of the submission-level vector
TEXT = 0  # page_number of the typed answer


class EmbeddingError(Exception):
    pass


class EmbeddingRateLimited(EmbeddingError):
    def __init__(self, msg: str, retry_after: float):
        super().__init__(msg)
        self.retry_after = retry_after


@dataclass
class Item:
    text: str | None = None
    image: bytes | None = None
    mime: str = "image/jpeg"


class Embedder(Protocol):
    model: str
    dims: int

    def embed(self, item: Item) -> list[float]: ...


class GeminiEmbedder:
    """Google's Gemini embedding API (gemini-embedding-2 takes text and images in one space).
    Note: on Google's free tier, Google may use the content to improve its products."""

    def __init__(self, client=None, model: str | None = None, dims: int | None = None):
        from google import genai
        from google.genai import errors, types

        s = get_settings()
        if client is None and not s.gemini_api_key:
            raise EmbeddingError("GEMINI_API_KEY is not set (needed for embeddings)")
        self._types, self._errors = types, errors
        self.client = client or genai.Client(api_key=s.gemini_api_key)
        self.model = model or s.embedding_model
        self.dims = dims or s.embedding_dims

    def embed(self, item: Item) -> list[float]:
        t = self._types
        part = t.Part.from_text(text=item.text) if item.text is not None else t.Part.from_bytes(data=item.image, mime_type=item.mime)
        try:
            resp = self.client.models.embed_content(
                model=self.model, contents=[part], config=t.EmbedContentConfig(output_dimensionality=self.dims))
        except self._errors.APIError as e:
            if getattr(e, "code", None) == 429:
                raise EmbeddingRateLimited(f"{self.model}: rate limit", 60) from e
            raise EmbeddingError(f"Gemini embedding error: {e}") from e
        if not resp.embeddings:
            raise EmbeddingError("Gemini returned no embedding")
        vec = list(resp.embeddings[0].values or [])
        if len(vec) != self.dims:
            raise EmbeddingError(f"expected {self.dims} dimensions, got {len(vec)}")
        return vec


def get_embedder() -> Embedder:
    name = get_settings().embedding_provider.lower()
    if name == "gemini":
        return GeminiEmbedder()
    raise EmbeddingError(f"Unknown EMBEDDING_PROVIDER '{name}' (use 'gemini')")


def _normalise(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _hash(*parts: bytes | str) -> str:
    h = hashlib.sha256(PREPROCESSING_VERSION.encode())
    for p in parts:
        h.update(p.encode() if isinstance(p, str) else p)
        h.update(b"\x00")
    return h.hexdigest()


def submission_items(sub: Submission) -> list[tuple[int, str, Item, int]]:
    """(page_number, modality, item, estimated tokens) for everything in a submission."""
    out: list[tuple[int, str, Item, int]] = []
    if (sub.text or "").strip():
        out.append((TEXT, "text", Item(text=sub.text.strip()), text_tokens(sub.text)))
    page = 0
    for key in sub.file_paths:
        pages, _ = page_images(key, max_side=EMBED_SIDE, max_pages=MAX_PAGES)
        for data, w, h in pages:
            page += 1
            if page > MAX_PAGES:
                return out
            out.append((page, "image", Item(image=data), image_tokens(w, h)))
    return out


def embed_submission(db: Session, sub: Submission, embedder: Embedder) -> SubmissionEmbedding | None:
    """Embed a submission (reusing stored vectors whose content hasn't changed). Returns the
    submission-level row, or None when there is nothing to embed (not turned in, empty,
    or only blank pages)."""
    if sub.status == "no_response":
        return None
    same_space = dict(embedding_model=embedder.model, dims=embedder.dims, preprocessing_version=PREPROCESSING_VERSION)
    existing = {(r.page_number, r.content_hash): r for r in
                db.query(SubmissionEmbedding).filter_by(submission_id=sub.id, source_type="student_answer", **same_space)}

    keep: list[SubmissionEmbedding] = []
    spent = Usage(model=embedder.model)
    for page, modality, item, est in submission_items(sub):
        h = _hash(item.text if item.text is not None else item.image)
        row = existing.get((page, h))
        if row is None:
            blank = item.image is not None and is_blank(item.image)
            vec = [] if blank else _normalise(embedder.embed(item))
            if not blank:
                spent = spent + Usage(input_tokens=est, calls=1, model=embedder.model)
            row = SubmissionEmbedding(submission_id=sub.id, coursework_id=sub.coursework_id, page_number=page,
                                      modality=modality, content_hash=h, vector=vec,
                                      info={"blank": True} if blank else {}, **same_space)
            db.add(row)
        keep.append(row)

    usable = [r for r in keep if r.vector]
    whole_hash = _hash(*[r.content_hash for r in keep]) if keep else ""
    whole = existing.get((WHOLE, whole_hash))
    if whole is None and usable:
        dims = embedder.dims
        mean = [sum(r.vector[i] for r in usable) / len(usable) for i in range(dims)]
        modality = "mixed" if len({r.modality for r in usable}) > 1 else usable[0].modality
        whole = SubmissionEmbedding(submission_id=sub.id, coursework_id=sub.coursework_id, page_number=WHOLE,
                                    modality=modality, content_hash=whole_hash, vector=_normalise(mean),
                                    info={"pages": len(usable), "blank_pages": len(keep) - len(usable)}, **same_space)
        db.add(whole)

    # drop vectors of this submission's older content (same space)
    current = {id(r) for r in keep} | ({id(whole)} if whole is not None and usable else set())
    for r in existing.values():
        if id(r) not in current:
            db.delete(r)
    if spent.calls:
        record(db, sub.coursework_id, "embed", spent, sub.id, estimated=True)
    db.commit()
    return whole if usable else None


def submission_vectors(db: Session, coursework_id: str, model: str, dims: int) -> dict[str, list[float]]:
    """Submission-level vectors of one assignment, in one embedding space only."""
    rows = db.query(SubmissionEmbedding).filter_by(
        coursework_id=coursework_id, page_number=WHOLE, embedding_model=model, dims=dims,
        preprocessing_version=PREPROCESSING_VERSION, source_type="student_answer")
    return {r.submission_id: r.vector for r in rows if r.vector}


def question_vectors_of(db: Session, coursework_id: str, key, question_id: str, model: str, dims: int) -> tuple[dict[str, list[float]], dict[str, str]]:
    """Per-submission vectors for one question: the mean of the pages matched to it and
    its part of the typed answer. Also {submission_id: why it has none}."""
    from app.grading.segmentation import current, pages_for

    space = dict(embedding_model=model, dims=dims, preprocessing_version=PREPROCESSING_VERSION)
    rows = db.query(SubmissionEmbedding).filter(SubmissionEmbedding.coursework_id == coursework_id,
                                                SubmissionEmbedding.page_number >= 0).filter_by(**space).all()
    pages: dict[str, dict[int, list[float]]] = {}
    texts: dict[str, list[float]] = {}
    qtexts: dict[str, list[float]] = {}
    for r in rows:
        if r.source_type == "question_text":
            if (r.info or {}).get("question_id") == question_id:
                qtexts[r.submission_id] = r.vector
        elif r.page_number == TEXT:
            texts[r.submission_id] = r.vector
        elif r.vector:
            pages.setdefault(r.submission_id, {})[r.page_number] = r.vector
    out, why = {}, {}
    for sub in db.query(Submission).filter_by(coursework_id=coursework_id):
        if sub.status == "no_response":
            continue
        seg = current(sub, key)
        if seg is None:
            why[sub.id] = "not split by question yet"
            continue
        chosen, _ = pages_for(seg, question_id)
        if chosen is None:
            why[sub.id] = "couldn't tell which pages answer this question"
            continue
        vecs = [pages.get(sub.id, {})[n] for n in chosen if n in pages.get(sub.id, {})]
        if sub.id in qtexts:
            vecs.append(qtexts[sub.id])
        elif sub.id in texts and question_id in (seg.get("text_missing") or []):
            vecs.append(texts[sub.id])  # labels not found: the whole typed answer
        if not vecs:
            why[sub.id] = "nothing written for this question"
            continue
        out[sub.id] = _normalise([sum(v[i] for v in vecs) / len(vecs) for i in range(dims)])
    return out, why
