"""Shared job queue in the database + a pool of workers.

Workers claim jobs with SELECT … FOR UPDATE SKIP LOCKED on Postgres, so any
number of web servers or `python -m app.worker` processes can share one queue.
A job whose worker died (no heartbeat for STALE_AFTER) goes back in the queue,
up to MAX_ATTEMPTS. Handlers are registered per kind with @handler("kind").
"""

import logging
import os
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Callable

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import Job

log = logging.getLogger("workqueue")

STALE_AFTER = timedelta(minutes=10)
HEARTBEAT_SECONDS = 30
MAX_ATTEMPTS = 3
IDLE_POLL_SECONDS = 2.0
KEEPALIVE_SECONDS = 240
ACTIVE = ("queued", "running")

_handlers: dict[str, Callable[[Session, Job], None]] = {}
_wake = threading.Event()
_started = False
_start_lock = threading.Lock()


def _now():
    return datetime.now(timezone.utc)


def handler(kind: str):
    def deco(fn):
        _handlers[kind] = fn
        return fn
    return deco


class Defer(Exception):
    """Raise from a handler to run the job again after `seconds` (not counted as an attempt)."""

    def __init__(self, seconds: float, reason: str):
        super().__init__(reason)
        self.seconds = seconds


def defer_kind(db: Session, kind: str, until: datetime, reason: str):
    """Hold every queued job of a kind until `until` (e.g. all grading when the AI quota is out)."""
    db.execute(
        update(Job).where(Job.kind == kind, Job.status == "queued")
        .where((Job.run_after.is_(None)) | (Job.run_after < until))
        .values(run_after=until, error=reason)
    )
    db.commit()


class Retry(Exception):
    """Raise from a handler to put the job back in the queue (counts as an attempt)."""


# ---------- producing ----------

def enqueue(db: Session, kind: str, *, ref="", label="", payload=None, user_id=None, group_id=None, status="queued") -> Job:
    job = Job(kind=kind, ref=ref, label=label, payload=payload or {}, user_id=user_id, group_id=group_id, status=status)
    db.add(job)
    db.commit()
    _wake.set()
    return job


def notify():
    """Wake idle workers in this process (others find new jobs within IDLE_POLL_SECONDS)."""
    _wake.set()


def active_group(db: Session, kind: str, ref: str) -> Job | None:
    """An unfinished batch of this kind for this assignment, if any."""
    for parent in db.query(Job).filter_by(kind=kind, ref=ref).order_by(Job.id.desc()).limit(3):
        if parent.status in ACTIVE or db.query(Job).filter(Job.group_id == parent.id, Job.status.in_(ACTIVE)).count():
            return parent
    return None


def progress(db: Session, job: Job) -> dict:
    children = db.query(Job).filter_by(group_id=job.id)
    counts = dict(db.query(Job.status, func.count()).filter_by(group_id=job.id).group_by(Job.status).all())
    total = sum(counts.values())
    pending = counts.get("queued", 0) + counts.get("running", 0)
    if job.status in ACTIVE:
        status = "running"
    elif job.status == "failed":
        status = "failed"
    elif pending:
        status = "running"
    else:
        status = "cancelled" if job.status == "cancelled" else "done"
    now = _now()
    waiting = children.filter(Job.status == "queued", Job.run_after > now)
    first = waiting.order_by(Job.run_after).first()
    resume_at = first.run_after if first else None
    if resume_at is not None and resume_at.tzinfo is None:  # SQLite drops the zone
        resume_at = resume_at.replace(tzinfo=timezone.utc)
    return {
        "id": job.id,
        "waiting": waiting.count(),
        "resume_at": resume_at.isoformat() if resume_at else None,
        "wait_reason": first.error if first else "",
        "kind": job.kind,
        "status": status,
        "error": job.error,
        "total": total if (total or job.status not in ACTIVE) else None,
        "done": counts.get("done", 0) + counts.get("failed", 0) + counts.get("cancelled", 0),
        "failed": [f"{c.label}: {c.error}" for c in children.filter_by(status="failed").limit(50)],
        "current": [c.label for c in children.filter_by(status="running").limit(10)],
        "result": job.payload.get("result"),
    }


def cancel(db: Session, job: Job):
    db.execute(update(Job).where(Job.group_id == job.id, Job.status == "queued").values(status="cancelled"))
    if job.status in ACTIVE:
        job.status = "cancelled"
    db.commit()


def is_cancelled(job_id: int) -> bool:
    with SessionLocal() as db:
        return db.get(Job, job_id).status == "cancelled"


# ---------- consuming ----------

def _requeue_stale(db: Session):
    cutoff = _now() - STALE_AFTER
    stale = db.query(Job).filter(Job.status == "running", Job.heartbeat_at < cutoff).all()
    for j in stale:
        j.status = "queued" if j.attempts < MAX_ATTEMPTS else "failed"
        if j.status == "failed":
            j.error = j.error or "worker stopped responding"
    if stale:
        db.commit()


def claim(db: Session) -> Job | None:
    now = _now()
    q = (
        select(Job.id)
        .where(Job.status == "queued", Job.kind != "group")
        .where((Job.run_after.is_(None)) | (Job.run_after <= now))
        .order_by(Job.id).limit(1)
    )
    if db.bind.dialect.name == "postgresql":
        q = q.with_for_update(skip_locked=True)
    job_id = db.execute(q).scalar()
    if job_id is None:
        db.rollback()
        return None
    # The conditional update makes the claim safe on SQLite too.
    res = db.execute(
        update(Job).where(Job.id == job_id, Job.status == "queued")
        .values(status="running", attempts=Job.attempts + 1, heartbeat_at=_now())
    )
    db.commit()
    return db.get(Job, job_id) if res.rowcount == 1 else None


def _heartbeat(job_id: int, stop: threading.Event):
    while not stop.wait(HEARTBEAT_SECONDS):
        with SessionLocal() as db:
            db.execute(update(Job).where(Job.id == job_id, Job.status == "running").values(heartbeat_at=_now()))
            db.commit()


def run_one(db: Session) -> bool:
    """Claim and run one job. Returns False when the queue is empty."""
    _requeue_stale(db)
    job = claim(db)
    if job is None:
        return False
    stop = threading.Event()
    threading.Thread(target=_heartbeat, args=(job.id, stop), daemon=True).start()
    try:
        _handlers[job.kind](db, job)
        db.refresh(job)
        if job.status == "running":
            job.status = "done"
    except Defer as e:
        db.rollback()
        job = db.get(Job, job.id)
        job.status, job.attempts, job.error = "queued", max(job.attempts - 1, 0), str(e)[:500]
        job.run_after = _now() + timedelta(seconds=e.seconds)
    except Retry as e:
        db.rollback()
        job = db.get(Job, job.id)
        job.status, job.error = ("queued" if job.attempts < MAX_ATTEMPTS else "failed"), str(e)[:500]
    except Exception as e:  # noqa: BLE001
        log.exception("job %s (%s) failed", job.id, job.kind)
        db.rollback()
        job = db.get(Job, job.id)
        job.status, job.error = "failed", f"{type(e).__name__}: {e}"[:500]
    finally:
        stop.set()
        db.commit()
    return True


def worker_loop(stop: threading.Event | None = None):
    import app.jobs_registry  # noqa: F401  (registers handlers)

    stop = stop or threading.Event()
    while not stop.is_set():
        try:
            with SessionLocal() as db:
                busy = run_one(db)
        except Exception:  # database hiccup: back off and retry
            log.exception("worker loop error")
            busy = False
            time.sleep(5)
        if not busy:
            _wake.wait(IDLE_POLL_SECONDS)
            _wake.clear()


def _keepalive():
    """Render's free plan sleeps after ~15 min without incoming requests.
    While there is queued work, ping our own public URL so it stays up."""
    url = os.environ.get("RENDER_EXTERNAL_URL")
    while url:
        time.sleep(KEEPALIVE_SECONDS)
        try:
            with SessionLocal() as db:
                soon = _now() + timedelta(minutes=10)
                pending = (
                    db.query(Job).filter(Job.status.in_(ACTIVE), Job.kind != "group")
                    .filter((Job.run_after.is_(None)) | (Job.run_after <= soon)).count()
                )
            if pending:
                urllib.request.urlopen(f"{url}/health", timeout=20).read()
        except Exception:
            pass


def start_workers(n: int):
    global _started
    with _start_lock:
        if _started or n <= 0:
            return
        _started = True
    for i in range(n):
        threading.Thread(target=worker_loop, daemon=True, name=f"worker-{i}").start()
    threading.Thread(target=_keepalive, daemon=True, name="keepalive").start()
