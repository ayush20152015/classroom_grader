"""The publisher helper: a small Playwright worker on the teacher's own computer.

Google lets only a person (a signed-in browser) grade assignments created in Classroom
itself. A hosted server must never hold the teacher's Google sign-in, so such publish
jobs wait here (status "waiting_for_helper") until the helper, which has its own
signed-in Chrome profile, claims them over HTTPS and reports back.

Teacher (signed in to the web app):  GET/POST/DELETE /helper/key
Helper (Authorization: Bearer cgh_…): GET /helper/ping, GET /helper/next,
                                      POST /helper/jobs/{id}/result,
                                      POST /helper/jobs/{id}/diagnostic?name=…
Anyone (no secrets inside):           GET /helper/install.sh, /helper/install.ps1,
                                      /helper/classroom-grader-helper.pyz
"""

import io
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth.router import current_user
from app.claude_app import keys
from app.db import get_db
from app.models import PublishJob, User
from app.publisher.jobs import approved_grades, held_results
from app.storage import store

router = APIRouter(prefix="/helper", tags=["publisher helper"])

ONLINE_WITHIN = timedelta(seconds=60)  # the helper asks for work every few seconds
CLAIM_EXPIRES = timedelta(minutes=15)  # a claimed job whose helper vanished goes back
HERE = Path(__file__).parent


def _base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def helper_online(db: Session, user: User) -> bool:
    seen = keys.last_seen(db, user, "helper")
    return seen is not None and datetime.now(timezone.utc) - seen < ONLINE_WITHIN


# ---------- for the teacher, in the web app ----------

@router.get("/key")
def helper_status(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return keys.status(db, user, "helper") | {"online": helper_online(db, user)}


@router.post("/key")
def create_helper_key(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """A new helper key (shown once) and the command that installs and starts the helper.
    Replaces any earlier helper key; the Claude connector link is not affected."""
    key = keys.create(db, user, "helper")
    base = _base(request)
    return {
        "key": key,
        "mac": f"curl -fsSL {base}/helper/install.sh | sh -s -- {key}",
        "windows": f'$env:CG_HELPER_KEY="{key}"; irm {base}/helper/install.ps1 | iex',
    }


@router.delete("/key")
def revoke_helper_key(db: Session = Depends(get_db), user: User = Depends(current_user)):
    keys.revoke(db, user, "helper")
    return {"ok": True}


# ---------- for the helper ----------

def helper_user(authorization: str = Header(default=""), db: Session = Depends(get_db)) -> User:
    token = authorization.removeprefix("Bearer ").strip()
    user = keys.user_for(db, token, "helper", touch_every=15) if token else None
    if user is None:
        raise HTTPException(401, "Unknown helper key: create a new one on the Connect Claude page")
    return user


@router.get("/ping")
def ping(user: User = Depends(helper_user)):
    return {"email": user.email}


@router.get("/next")
def next_job(db: Session = Depends(get_db), user: User = Depends(helper_user)):
    """Claim the oldest publish job waiting for this teacher's helper (204 if none)."""
    stale = datetime.now(timezone.utc) - CLAIM_EXPIRES
    q = (
        db.query(PublishJob)
        .filter(PublishJob.user_id == user.id, PublishJob.method == "helper")
        .filter((PublishJob.status == "waiting_for_helper")
                | ((PublishJob.status == "running") & (PublishJob.claimed_at < stale)))
        .order_by(PublishJob.id)
    )
    if db.bind.dialect.name == "postgresql":
        q = q.with_for_update(skip_locked=True)
    job = q.first()
    if job is None:
        return Response(status_code=204)
    grades, _ = approved_grades(db, job.coursework_id)
    job.status, job.claimed_at, job.error = "running", datetime.now(timezone.utc), ""
    db.commit()
    return {
        "job_id": job.id,
        "course_id": job.course_id,
        "coursework_id": job.coursework_id,
        "assignment_title": job.assignment_title or "",
        "mode": job.mode,
        "grades": [{"submission_id": g.submission_id, "student": g.student, "score": g.score} for g in grades],
    }


class HelperResult(BaseModel):
    status: Literal["done", "failed", "needs_login"]
    results: list[dict] = []
    error: str = ""


@router.post("/jobs/{job_id}/result")
def report(job_id: int, body: HelperResult, db: Session = Depends(get_db), user: User = Depends(helper_user)):
    job = db.get(PublishJob, job_id)
    if job is None or job.user_id != user.id or job.method != "helper":
        raise HTTPException(404, "No such job")
    if job.status != "running":
        raise HTTPException(409, f"Job is {job.status}")
    _, held = approved_grades(db, job.coursework_id)
    keep = ("submission_id", "student", "score", "result", "detail", "screenshot")
    job.results = [{k: r.get(k, "") for k in keep} for r in body.results] + held_results(held)
    job.status, job.error = body.status, body.error[:2000]
    db.commit()
    return {"ok": True}


# What the helper saw when a page wasn't what it expected (a screenshot and an outline)
DIAGNOSTIC_NAMES = {f"{page}.{ext}" for page in ("assignment_page", "grades_page") for ext in ("png", "txt")}
DIAGNOSTIC_MAX_BYTES = 3_000_000


@router.post("/jobs/{job_id}/diagnostic")
async def upload_diagnostic(job_id: int, name: str, request: Request, db: Session = Depends(get_db),
                            user: User = Depends(helper_user)):
    job = db.get(PublishJob, job_id)
    if job is None or job.user_id != user.id or job.method != "helper":
        raise HTTPException(404, "No such job")
    if name not in DIAGNOSTIC_NAMES:
        raise HTTPException(400, "Unknown diagnostic file")
    body = await request.body()
    if len(body) > DIAGNOSTIC_MAX_BYTES:
        raise HTTPException(413, "Too large")
    kind = "image/png" if name.endswith(".png") else "text/plain"
    path = store().put(f"publish/job_{job.id}/diag/{name}", body, kind)
    job.diagnostics = [d for d in (job.diagnostics or []) if d["name"] != name] + [{"name": name, "path": path}]
    db.commit()
    return {"ok": True}


# ---------- downloads ----------

_PYZ: bytes | None = None


def helper_pyz() -> bytes:
    """The helper as one runnable file: its main script plus the browser publisher
    modules it shares with the app (Playwright is installed next to it)."""
    global _PYZ
    if _PYZ is None:
        import hashlib
        modules = {name: (HERE / name).read_text() for name in ("browser_writer.py", "browser_selectors.py", "types.py")}
        main = (HERE / "helper_client.py").read_text()
        build = hashlib.sha256((main + "".join(modules.values())).encode()).hexdigest()[:8]
        main = main.replace('BUILD = "dev"', f'BUILD = "{build}"', 1)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("__main__.py", main)
            z.writestr("app/__init__.py", "")
            z.writestr("app/publisher/__init__.py", "")
            for name, src in modules.items():
                z.writestr(f"app/publisher/{name}", src)
        _PYZ = buf.getvalue()
    return _PYZ


@router.get("/classroom-grader-helper.pyz")
def download_helper():
    return Response(helper_pyz(), media_type="application/octet-stream",
                    headers={"Content-Disposition": 'attachment; filename="classroom-grader-helper.pyz"'})


@router.get("/install.sh", response_class=PlainTextResponse)
def install_sh(request: Request):
    return (HERE / "helper_install.sh").read_text().replace("__SERVER__", _base(request))


@router.get("/install.ps1", response_class=PlainTextResponse)
def install_ps1(request: Request):
    return (HERE / "helper_install.ps1").read_text().replace("__SERVER__", _base(request))
