"""Background sync: fetching big attachments can take minutes, longer than a
web request should stay open on free hosting. A sync runs in a thread and the
UI polls its progress. Each submission is saved as soon as it's ready, so a
failure part-way keeps everything fetched before it."""

import os
import threading
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.config import get_settings
from app.db import SessionLocal
from app.models import Submission
from app.submissions import files as subfiles
from app.submissions.classroom import ClassroomClient, drive_file_ids, map_status

WORKERS = 2  # parallel students; keeps memory low on a 512 MB instance
KEEPALIVE_SECONDS = 240

_jobs: dict[str, dict] = {}
_lock = threading.Lock()
_local = threading.local()


def get(job_id: str) -> dict | None:
    return _jobs.get(job_id)


def running_for(coursework_id: str) -> dict | None:
    return next((j for j in _jobs.values() if j["coursework_id"] == coursework_id and j["status"] == "running"), None)


def start(creds, course_id: str, coursework_id: str) -> dict:
    with _lock:
        if job := running_for(coursework_id):
            return job
        job = {"id": uuid.uuid4().hex[:12], "coursework_id": coursework_id, "status": "running",
               "total": None, "done": 0, "reused": 0, "current": [], "errors": [], "error": None}
        _jobs[job["id"]] = job
    threading.Thread(target=_run, args=(job, creds, course_id, coursework_id), daemon=True).start()
    return job


def _client(creds) -> ClassroomClient:
    # googleapiclient isn't thread-safe: one client per worker thread
    if getattr(_local, "creds", None) is not creds:
        _local.client, _local.creds = ClassroomClient(creds), creds
    return _local.client


def _already_synced(s: dict) -> bool:
    """Saved before with every attachment accounted for and its pages still on disk."""
    with SessionLocal() as db:
        row = db.get(Submission, s["id"])
        if not row or row.status != map_status(s):
            return False
        if row.status == "no_response":
            return True
        files_ok = all(Path(p).exists() for p in row.file_paths)
        return files_ok and len(row.file_paths) + len(row.skipped_files or []) == len(drive_file_ids(s)) and not any(
            "download failed" in x for x in row.skipped_files or []
        )


def _one(job, creds, s, names, course_id, coursework_id, base: Path):
    name = names.get(s["userId"], s["userId"])
    if _already_synced(s):
        with _lock:
            job["done"] += 1
            job["reused"] += 1
        return
    with _lock:
        job["current"].append(name)
    try:
        status = map_status(s)
        ready, skipped = [], []
        if status != "no_response":
            client, sub_dir = _client(creds), base / s["id"]
            downloaded = []
            for fid in drive_file_ids(s):
                try:
                    downloaded.append(client.download(fid, sub_dir / "raw"))
                except Exception as e:  # one bad file shouldn't lose the rest
                    skipped.append(f"{fid} (download failed: {e})"[:200])
            r, sk = subfiles.prepare(downloaded, sub_dir / "pages")
            ready, skipped = r, skipped + sk
        with SessionLocal() as db:
            row = db.get(Submission, s["id"]) or Submission(id=s["id"])
            row.course_id, row.coursework_id = course_id, coursework_id
            row.student_id, row.student_name = s["userId"], name
            row.status, row.text = status, s.get("shortAnswerSubmission", {}).get("answer", "")
            row.file_paths, row.skipped_files = ready, skipped
            db.add(row)
            db.commit()
    except Exception as e:
        with _lock:
            job["errors"].append(f"{name}: {e}"[:300])
    finally:
        with _lock:
            job["current"].remove(name)
            job["done"] += 1


def _keepalive(job):
    """Render's free plan sleeps after ~15 min without incoming requests, which
    would kill a long sync. Ping our own public URL while the job runs."""
    url = os.environ.get("RENDER_EXTERNAL_URL")
    if not url:
        return
    stop = threading.Event()
    job["_stop"] = stop
    while not stop.wait(KEEPALIVE_SECONDS):
        try:
            urllib.request.urlopen(f"{url}/health", timeout=20).read()
        except Exception:
            pass


def _run(job, creds, course_id, coursework_id):
    threading.Thread(target=_keepalive, args=(job,), daemon=True).start()
    try:
        client = ClassroomClient(creds)
        names = client.students(course_id)
        subs = client.submissions(course_id, coursework_id)
        job["total"] = len(subs)
        base = get_settings().storage_dir / "submissions" / coursework_id
        with ThreadPoolExecutor(WORKERS) as pool:
            for s in sorted(subs, key=lambda x: x["id"]):
                pool.submit(_one, job, creds, s, names, course_id, coursework_id, base)
        job["status"] = "done"
    except Exception as e:
        job["status"], job["error"] = "failed", str(e)[:500]
    finally:
        if stop := job.pop("_stop", None):
            stop.set()
