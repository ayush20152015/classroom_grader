"""Handlers for each kind of background job (run by app.workqueue workers)."""

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from app.answer_key.router import latest_key
from app.config import get_settings
from app.grading import references
from app.grading.questions import questions_of
from app.auth.google import decrypt_credentials, fresh
from app.grading.grader import GradingError
from app.grading.providers import RateLimited
from app.models import Job, Submission, User
from app.storage import store
from app.storage_admin import remember_size
from app.submissions import files as subfiles
from app.submissions.classroom import ClassroomClient, drive_file_ids, map_status
from app.workqueue import Defer, defer_kind, handler, notify


def _client(db: Session, job: Job) -> ClassroomClient:
    user = db.get(User, job.user_id)
    return ClassroomClient(fresh(decrypt_credentials(user.encrypted_token)))


# ---------- fetching submissions ----------

@handler("sync")
def sync(db: Session, job: Job):
    """List an assignment's submissions and queue one job per student."""
    p = job.payload
    client = _client(db, job)
    names = client.students(p["course_id"])
    for s in sorted(client.submissions(p["course_id"], p["coursework_id"]), key=lambda x: x["id"]):
        name = names.get(s["userId"], s["userId"])
        db.add(Job(kind="sync_one", ref=p["coursework_id"], label=name, user_id=job.user_id, group_id=job.id,
                   payload={"course_id": p["course_id"], "coursework_id": p["coursework_id"], "name": name, "sub": s}))
    db.commit()
    notify()


def _already_synced(db: Session, s: dict) -> bool:
    """Saved before with every attachment accounted for and its pages still in storage."""
    row = db.get(Submission, s["id"])
    if not row or row.status != map_status(s):
        return False
    if row.status == "no_response":
        return True
    skipped = row.skipped_files or []
    if any("download failed" in x for x in skipped):
        return False
    return len(row.file_paths) + len(skipped) == len(drive_file_ids(s)) and all(store().exists(k) for k in row.file_paths)


@handler("sync_one")
def sync_one(db: Session, job: Job):
    p, s = job.payload, job.payload["sub"]
    if _already_synced(db, s):
        return
    status = map_status(s)
    keys, skipped = [], []
    if status != "no_response":
        client = _client(db, job)
        with tempfile.TemporaryDirectory() as tmp:
            tmp, downloaded = Path(tmp), []
            for fid in drive_file_ids(s):
                try:
                    downloaded.append(client.download(fid, tmp / "raw"))
                except Exception as e:  # one bad file shouldn't lose the rest
                    skipped.append(f"{fid} (download failed: {e})"[:200])
            ready, sk = subfiles.prepare(downloaded, tmp / "pages")
            skipped += sk
            for path in map(Path, ready):
                key = f"submissions/{p['coursework_id']}/{s['id']}/{path.name}"
                data = path.read_bytes()
                keys.append(store().put(key, data))
                remember_size(db, key, len(data))
    row = db.get(Submission, s["id"]) or Submission(id=s["id"])
    row.course_id, row.coursework_id = p["course_id"], p["coursework_id"]
    row.student_id, row.student_name = s["userId"], p["name"]
    row.status, row.text = status, s.get("shortAnswerSubmission", {}).get("answer", "")
    row.file_paths, row.skipped_files = keys, skipped
    row.synced_at, row.files_removed = datetime.now(timezone.utc), None
    db.add(row)
    db.commit()
    if get_settings().representative_grading in ("shadow", "on") and row.status != "no_response":
        # embeddings for finding similar answers; never used to decide a grade
        db.add(Job(kind="embed", ref=p["coursework_id"], label=p["name"], user_id=job.user_id,
                   payload={"submission_id": row.id}))
        db.commit()
        notify()


# ---------- embeddings (representative grading) ----------

@handler("embed")
def embed(db: Session, job: Job):
    from app.grading.embeddings import EmbeddingError, EmbeddingRateLimited, embed_submission, get_embedder

    sub = db.get(Submission, job.payload["submission_id"])
    if sub is None:
        return
    try:
        embedder = get_embedder()
        embed_submission(db, sub, embedder)
        key = latest_key(db, sub.coursework_id)
        if key is not None and questions_of(key):
            from app.grading.segmentation import segment_submission
            segment_submission(db, key, sub, embedder=embedder)
            embed_question_texts(db, key, sub, embedder)
    except EmbeddingRateLimited as e:
        raise Defer(e.retry_after, "Waiting for the embedding API's rate limit") from e
    except EmbeddingError as e:
        raise RuntimeError(str(e)) from e


# ---------- grading ----------

@handler("grade")
def grade(db: Session, job: Job):
    from app.grading.router import grade_one  # late import: router imports this module's queue

    key = latest_key(db, job.payload["coursework_id"])
    if key is None:
        raise RuntimeError("No answer key for this assignment")
    sub = db.get(Submission, job.payload["submission_id"])
    try:
        if references.wanted(key) and not references.pages(db, key.id) and references.indexing(db, key):
            raise Defer(15, "Waiting for the answer key's reference pages to be indexed")
        grade_one(db, key, sub, skip_clustered=job.payload.get("skip_clustered", False))
    except RateLimited as e:
        # The quota is shared by every grading job: hold them all, then carry on.
        until = datetime.now(timezone.utc) + timedelta(seconds=e.retry_after)
        reason = "Waiting for the AI's daily free quota to reset" if e.daily else "Waiting for the AI's per-minute limit"
        defer_kind(db, "grade", until, reason)
        raise Defer(e.retry_after, reason) from e
    except GradingError as e:
        raise RuntimeError(str(e)) from e


@handler("grade_cluster")
def grade_cluster(db: Session, job: Job):
    """Grade one cluster: its representative in full, then verify each member."""
    from app.grading.representative import grade_cluster as run_cluster
    from app.models import ClusterRun

    key = latest_key(db, job.payload["coursework_id"])
    run = db.get(ClusterRun, job.payload["run_id"])
    if key is None or run is None or run.answer_key_id != key.id:
        raise RuntimeError("The answer key changed since the answers were grouped: group them again")
    cluster = next((c for c in run.clusters if c["cluster_id"] == job.payload["cluster_id"]), None)
    if cluster is None:
        raise RuntimeError("Cluster not found")
    try:
        run_cluster(db, key, run, cluster)
    except RateLimited as e:
        until = datetime.now(timezone.utc) + timedelta(seconds=e.retry_after)
        reason = "Waiting for the AI's daily free quota to reset" if e.daily else "Waiting for the AI's per-minute limit"
        defer_kind(db, "grade_cluster", until, reason)
        raise Defer(e.retry_after, reason) from e
    except GradingError as e:
        raise RuntimeError(str(e)) from e


@handler("transcribe")
def transcribe(db: Session, job: Job):
    """Turn a submission into text and embed it per question (predicted grades)."""
    from app.grading import prediction
    from app.grading.embeddings import EmbeddingError, EmbeddingRateLimited, get_embedder

    sub = db.get(Submission, job.payload["submission_id"])
    if sub is None or sub.files_removed:
        return
    key = latest_key(db, sub.coursework_id)
    if key is None:
        return
    try:
        prediction.transcribe_submission(db, key, sub)
        prediction.embed_transcript(db, key, sub, get_embedder())
    except RateLimited as e:
        until = datetime.now(timezone.utc) + timedelta(seconds=e.retry_after)
        reason = "Waiting for the AI's daily free quota to reset" if e.daily else "Waiting for the AI's per-minute limit"
        defer_kind(db, "transcribe", until, reason)
        raise Defer(e.retry_after, reason) from e
    except EmbeddingRateLimited as e:
        raise Defer(e.retry_after, "Waiting for the embedding API's rate limit") from e
    except (GradingError, EmbeddingError) as e:
        raise RuntimeError(str(e)) from e


@handler("index_key")
def index_key(db: Session, job: Job):
    """Split an answer key's reference files into pages tagged by question."""
    from app.models import AnswerKey

    key = db.get(AnswerKey, int(job.ref))
    if key is None or latest_key(db, key.coursework_id).id != key.id:
        return  # replaced since
    try:
        references.index_key(db, key)
    except RateLimited as e:
        raise Defer(e.retry_after, "Waiting for the AI's limit to index the answer key") from e


def embed_question_texts(db: Session, key, sub: Submission, embedder) -> None:
    """Typed answers split by question: one vector per question's part, for grouping by question."""
    from app.grading.embeddings import PREPROCESSING_VERSION, Item, _hash, _normalise
    from app.models import SubmissionEmbedding

    seg = sub.segments or {}
    space = dict(embedding_model=embedder.model, dims=embedder.dims, preprocessing_version=PREPROCESSING_VERSION)
    old = {(r.info or {}).get("question_id"): r for r in db.query(SubmissionEmbedding).filter_by(
        submission_id=sub.id, source_type="question_text", **space)}
    for qid, text in (seg.get("text") or {}).items():
        if qid in (seg.get("text_missing") or []) or not text.strip():
            if qid in old:
                db.delete(old.pop(qid))
            continue
        h = _hash(text)
        if qid in old and old[qid].content_hash == h:
            continue
        if qid in old:
            db.delete(old.pop(qid))
        db.add(SubmissionEmbedding(submission_id=sub.id, coursework_id=sub.coursework_id, page_number=0,
                                   modality="text", content_hash=h, source_type="question_text",
                                   info={"question_id": qid}, vector=_normalise(embedder.embed(Item(text=text))), **space))
    db.commit()


# ---------- publishing ----------

@handler("publish")
def publish(db: Session, job: Job):
    from app.publisher.jobs import run_job

    run_job(job.payload["publish_job_id"], queue_job_id=job.id)
