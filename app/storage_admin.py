"""How full the database and file storage are, and removing an assignment's stored data.

The free tiers are small (Neon 0.5 GB database, Supabase 1 GB files). Student pages are
by far the biggest thing stored, then embeddings in the database. A teacher can remove an
assignment's student files once it is graded (grades and the answer key stay), or delete
the assignment from this app entirely. Nothing in Google Classroom is touched.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from app.auth.router import current_user, google_credentials
from app.config import get_settings
from app.db import engine, get_db
from app.models import (
    AnswerKey, AssignmentInfo, ClusterRun, FileSize, Grade, Job, PublishJob, QuestionGrade, ReferenceChunk,
    Submission, SubmissionEmbedding, UsageEvent, User,
)
from app.storage import store

router = APIRouter(prefix="/storage", tags=["storage"])

MEASURE_PER_CALL = 400  # files without a recorded size, measured per request (then remembered)
ACTIVE_PUBLISH = ("queued", "running", "waiting_for_helper")


# ---------- sizes ----------

def remember_size(db: Session, key: str, n: int) -> None:
    """Record a file's size as it is written (no commit)."""
    row = db.get(FileSize, key) or FileSize(key=key)
    row.bytes = n
    db.add(row)


def file_sizes(db: Session, keys: list[str]) -> tuple[dict[str, int], int]:
    """Size of each key: recorded, else measured (up to MEASURE_PER_CALL) and recorded.
    Returns (sizes, how many are still unmeasured)."""
    keys = list(dict.fromkeys(k for k in keys if k))
    known: dict[str, int] = {}
    for i in range(0, len(keys), 500):
        known |= {r.key: r.bytes for r in db.query(FileSize).filter(FileSize.key.in_(keys[i:i + 500]))}
    missing = [k for k in keys if k not in known]
    todo, left = missing[:MEASURE_PER_CALL], len(missing) - min(len(missing), MEASURE_PER_CALL)
    if todo:
        def measure(k):
            try:
                return k, store().size(k)
            except Exception:
                return k, None
        with ThreadPoolExecutor(max_workers=16) as pool:
            for k, n in pool.map(measure, todo):
                n = n or 0  # gone from storage: counts as nothing
                known[k] = n
                remember_size(db, k, n)
        db.commit()
    return known, left


def database_bytes(db: Session) -> int:
    if engine.dialect.name == "postgresql":
        return int(db.execute(text("SELECT pg_database_size(current_database())")).scalar() or 0)
    if engine.dialect.name == "sqlite":
        pages = db.execute(text("PRAGMA page_count")).scalar() or 0
        size = db.execute(text("PRAGMA page_size")).scalar() or 0
        return int(pages * size)
    return 0


def _keys_for(db: Session, cw: str) -> dict[str, list[str]]:
    subs = db.query(Submission.file_paths).filter_by(coursework_id=cw).all()
    key_ids = [k.id for k in db.query(AnswerKey.id).filter_by(coursework_id=cw)]
    key_files = [p for (paths,) in db.query(AnswerKey.diagram_paths).filter_by(coursework_id=cw) for p in paths or []]
    pages = [p for (p,) in db.query(ReferenceChunk.path).filter(ReferenceChunk.answer_key_id.in_(key_ids)) if p] if key_ids else []
    publish = [p for (p,) in db.query(PublishJob.csv_path).filter_by(coursework_id=cw) if p]
    for (diag,) in db.query(PublishJob.diagnostics).filter_by(coursework_id=cw):
        publish += [d.get("path") for d in diag or [] if isinstance(d, dict) and d.get("path")]
    return {
        "students": [p for (paths,) in subs for p in paths or []],
        "answer_key": list(dict.fromkeys(key_files + pages)),
        "publish": publish,
    }


def _db_estimate(db: Session, cw: str) -> int:
    """Rough bytes this assignment takes in the database (embeddings dominate)."""
    emb = db.query(func.count(SubmissionEmbedding.id)).filter_by(coursework_id=cw).scalar() or 0
    dims = get_settings().embedding_dims
    subs = db.query(func.count(Submission.id)).filter_by(coursework_id=cw).scalar() or 0
    qg = (db.query(func.count(QuestionGrade.id)).join(Submission, Submission.id == QuestionGrade.submission_id)
          .filter(Submission.coursework_id == cw).scalar() or 0)
    other = (db.query(func.count(UsageEvent.id)).filter_by(coursework_id=cw).scalar() or 0) + \
            (db.query(func.count(Job.id)).filter(Job.ref.in_([cw, f"grade:{cw}"])).scalar() or 0)
    return emb * (dims * 12 + 300) + subs * 6000 + qg * 3000 + other * 400


def _last_activity(db: Session, cw: str) -> datetime | None:
    times = [
        db.query(func.max(Submission.synced_at)).filter_by(coursework_id=cw).scalar(),
        db.query(func.max(Job.created_at)).filter(Job.ref.in_([cw, f"grade:{cw}"])).scalar(),
        db.query(func.max(UsageEvent.created_at)).filter_by(coursework_id=cw).scalar(),
        db.query(func.max(PublishJob.created_at)).filter_by(coursework_id=cw).scalar(),
        db.query(func.max(AnswerKey.created_at)).filter_by(coursework_id=cw).scalar(),
        (db.query(func.max(QuestionGrade.created_at)).join(Submission, Submission.id == QuestionGrade.submission_id)
         .filter(Submission.coursework_id == cw).scalar()),
    ]
    times = [t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t for t in times if t]
    return max(times) if times else None


def _level(used: int, limit: int) -> str:
    pct = 100 * used / limit if limit else 0
    return "full" if pct >= 95 else "warn" if pct >= get_settings().storage_warn_pct else "ok"


def summary(db: Session, keys: list[str] | None = None) -> dict:
    """Totals and the warning level, for the banner."""
    s = get_settings()
    db_used = database_bytes(db)
    if keys is None:
        keys = [p for (paths,) in db.query(Submission.file_paths) for p in paths or []]
        keys += [p for (paths,) in db.query(AnswerKey.diagram_paths) for p in paths or []]
        keys += [p for (p,) in db.query(ReferenceChunk.path) if p]
        keys += [p for (p,) in db.query(PublishJob.csv_path) if p]
    sizes, unmeasured = file_sizes(db, keys)
    files_used = sum(sizes.get(k, 0) for k in set(keys))
    db_limit, files_limit = s.db_limit_mb * 1024 * 1024, s.files_limit_mb * 1024 * 1024
    levels = [_level(db_used, db_limit), _level(files_used, files_limit)]
    level = "full" if "full" in levels else "warn" if "warn" in levels else "ok"
    return {
        "database": {"used": db_used, "limit": db_limit, "level": levels[0]},
        "files": {"used": files_used, "limit": files_limit, "level": levels[1], "unmeasured": unmeasured},
        "level": level,
        "warn_pct": s.storage_warn_pct,
    }


# ---------- endpoints ----------

def _my_courses(creds) -> dict[str, str]:
    from app.submissions.classroom import ClassroomClient
    return {c["id"]: c["name"] for c in ClassroomClient(creds).courses()}


@router.get("/summary")
def storage_summary(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return summary(db)


@router.get("")
def storage_page(db: Session = Depends(get_db), creds=Depends(google_credentials)):
    """Usage, and every assignment with stored data in the classes this teacher teaches."""
    s = get_settings()
    courses = _my_courses(creds)
    cws = {cw: course for cw, course in db.query(Submission.coursework_id, Submission.course_id).distinct()}
    cws |= {cw: course for cw, course in db.query(AnswerKey.coursework_id, AnswerKey.course_id).distinct()}
    info = {i.coursework_id: i for i in db.query(AssignmentInfo)}
    idle_before = datetime.now(timezone.utc) - timedelta(days=s.storage_idle_days)
    rows, all_keys = [], []
    for cw, course_id in cws.items():
        if course_id not in courses:
            continue  # another teacher's class
        keys = _keys_for(db, cw)
        all_keys += [k for v in keys.values() for k in v]
        subs = db.query(Submission).filter_by(coursework_id=cw).all()
        ids = [x.id for x in subs]
        grades = db.query(Grade).filter(Grade.submission_id.in_(ids)).all() if ids else []
        published = (db.query(PublishJob).filter_by(coursework_id=cw, mode="live", status="done")
                     .order_by(PublishJob.created_at.desc()).first())
        last = _last_activity(db, cw)
        turned_in = [x for x in subs if x.status != "no_response"]
        graded = {g.submission_id for g in grades}
        rows.append({
            "coursework_id": cw,
            "course_id": course_id,
            "course": courses[course_id],
            "title": info[cw].title if cw in info and info[cw].title else None,
            "submissions": len(subs),
            "turned_in": len(turned_in),
            "graded": sum(1 for x in turned_in if x.id in graded),
            "approved": sum(1 for g in grades if g.approved),
            "files_removed": sum(1 for x in subs if x.files_removed),
            "published_at": published.created_at.isoformat() if published else None,
            "last_activity": last.isoformat() if last else None,
            "idle": bool(last and last < idle_before),
            "has_answer_key": any(True for _ in db.query(AnswerKey.id).filter_by(coursework_id=cw).limit(1)),
            "_keys": keys,
            "database_bytes": _db_estimate(db, cw),
        })
    out = summary(db)
    sizes, _ = file_sizes(db, all_keys)
    for r in rows:
        keys = r.pop("_keys")
        r["student_files_bytes"] = sum(sizes.get(k, 0) for k in set(keys["students"]))
        r["other_files_bytes"] = sum(sizes.get(k, 0) for k in set(keys["answer_key"] + keys["publish"]))
        r["suggest_remove"] = (r["idle"] or bool(r["published_at"])) and r["student_files_bytes"] > 0 \
            and r["turned_in"] > 0 and r["graded"] >= r["turned_in"]
    rows.sort(key=lambda r: (not r["suggest_remove"], -(r["student_files_bytes"] + r["database_bytes"])))
    return out | {"assignments": rows, "idle_days": s.storage_idle_days}


def busy(db: Session, cw: str) -> bool:
    if db.query(Job.id).filter(Job.ref.in_([cw, f"grade:{cw}", f"predict:{cw}"]), Job.status.in_(("queued", "running"))).first():
        return True
    key_ids = [str(k.id) for k in db.query(AnswerKey.id).filter_by(coursework_id=cw)]
    if key_ids and db.query(Job.id).filter(Job.kind == "index_key", Job.ref.in_(key_ids),
                                           Job.status.in_(("queued", "running"))).first():
        return True
    return db.query(PublishJob.id).filter(PublishJob.coursework_id == cw, PublishJob.status.in_(ACTIVE_PUBLISH)).first() is not None


def remove_assignment(db: Session, cw: str, scope: str) -> dict:
    """scope="files": delete the students' stored files and what was computed from them
    (embeddings, groups, page splits); grades, feedback and the answer key stay.
    scope="all": delete everything this app stored for the assignment."""
    if scope not in ("files", "all"):
        raise ValueError("scope must be files or all")
    keys = _keys_for(db, cw)
    doomed = keys["students"] + (keys["answer_key"] + keys["publish"] if scope == "all" else [])
    sizes, _ = file_sizes(db, doomed)
    freed = sum(sizes.get(k, 0) for k in set(doomed))
    store().delete(doomed)
    sub_ids = [x.id for x in db.query(Submission.id).filter_by(coursework_id=cw)]
    db.query(SubmissionEmbedding).filter_by(coursework_id=cw).delete(synchronize_session=False)
    db.query(ClusterRun).filter_by(coursework_id=cw).delete(synchronize_session=False)
    if scope == "files":
        for sub in db.query(Submission).filter_by(coursework_id=cw):
            if sub.file_paths:
                sub.files_removed = True
            sub.file_paths, sub.segments, sub.content_hash, sub.transcript = [], None, None, None
    else:
        key_ids = [k.id for k in db.query(AnswerKey.id).filter_by(coursework_id=cw)]
        if sub_ids:
            db.query(Grade).filter(Grade.submission_id.in_(sub_ids)).delete(synchronize_session=False)
            db.query(QuestionGrade).filter(QuestionGrade.submission_id.in_(sub_ids)).delete(synchronize_session=False)
        if key_ids:
            db.query(Grade).filter(Grade.answer_key_id.in_(key_ids)).delete(synchronize_session=False)
            db.query(ReferenceChunk).filter(ReferenceChunk.answer_key_id.in_(key_ids)).delete(synchronize_session=False)
            db.query(Job).filter(Job.kind == "index_key", Job.ref.in_([str(i) for i in key_ids])).delete(synchronize_session=False)
        db.query(Submission).filter_by(coursework_id=cw).delete(synchronize_session=False)
        db.query(AnswerKey).filter_by(coursework_id=cw).delete(synchronize_session=False)
        db.query(PublishJob).filter_by(coursework_id=cw).delete(synchronize_session=False)
        groups = [j.id for j in db.query(Job.id).filter(Job.ref.in_([cw, f"grade:{cw}", f"predict:{cw}"]))]
        if groups:
            db.query(Job).filter(or_(Job.id.in_(groups), Job.group_id.in_(groups))).delete(synchronize_session=False)
        db.query(UsageEvent).filter_by(coursework_id=cw).delete(synchronize_session=False)
        db.query(AssignmentInfo).filter_by(coursework_id=cw).delete(synchronize_session=False)
    for i in range(0, len(doomed), 500):
        db.query(FileSize).filter(FileSize.key.in_(doomed[i:i + 500])).delete(synchronize_session=False)
    db.commit()
    return {"scope": scope, "files_deleted": len(set(doomed)), "bytes_freed": freed, "submissions": len(sub_ids)}


@router.delete("/assignments/{coursework_id}")
def delete_assignment_data(coursework_id: str, scope: str = "files", db: Session = Depends(get_db),
                           creds=Depends(google_credentials)):
    if scope not in ("files", "all"):
        raise HTTPException(422, "scope must be 'files' or 'all'")
    courses = _my_courses(creds)
    course_ids = {c for (c,) in db.query(Submission.course_id).filter_by(coursework_id=coursework_id).distinct()}
    course_ids |= {c for (c,) in db.query(AnswerKey.course_id).filter_by(coursework_id=coursework_id).distinct()}
    if not course_ids:
        raise HTTPException(404, "Nothing is stored for this assignment")
    if not course_ids <= set(courses):
        raise HTTPException(403, "This assignment is in a class you don't teach")
    if busy(db, coursework_id):
        raise HTTPException(409, "This assignment is still being fetched, graded or published: wait until that "
                                 "finishes (or cancel it), then try again.")
    return remove_assignment(db, coursework_id, scope)
