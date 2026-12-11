"""Who may see what: a teacher reaches a class's data only if they teach that class.

Every route and connector tool that takes a course, assignment (coursework) or submission id
checks it here. "Teaches" means Google Classroom lists the course for the signed-in account
with teacherId="me". The list is cached for a few minutes per account and re-read once on a
miss, so a class created a moment ago is found.

Anything the account doesn't teach answers 404 "Not found", so ids of other teachers' classes
can't be probed.
"""
import threading
import time

from fastapi import Depends, HTTPException
from google.auth.exceptions import RefreshError
from sqlalchemy.orm import Session

from app.auth.google import decrypt_credentials, fresh
from app.auth.router import current_user
from app.db import get_db
from app.models import AnswerKey, AssignmentInfo, Submission, User

TTL_SECONDS = 300
_cache: dict[int, tuple[float, frozenset[str]]] = {}
_lock = threading.Lock()


class NoAccess(Exception):
    """The account doesn't teach the class (or the id doesn't exist)."""


class GoogleExpired(Exception):
    """The account's Google sign-in has expired: it must sign in again."""


def _fetch_course_ids(user: User) -> frozenset[str]:
    from app.submissions.classroom import ClassroomClient
    try:
        creds = fresh(decrypt_credentials(user.encrypted_token))
    except RefreshError as e:
        raise GoogleExpired() from e
    return frozenset(c["id"] for c in ClassroomClient(creds).courses())


def my_course_ids(user: User, refresh: bool = False) -> frozenset[str]:
    """Ids of the courses this account teaches (cached)."""
    now = time.monotonic()
    with _lock:
        hit = _cache.get(user.id)
    if hit and not refresh and now - hit[0] < TTL_SECONDS:
        return hit[1]
    ids = _fetch_course_ids(user)
    with _lock:
        _cache[user.id] = (now, ids)
    return ids


def forget(user_id: int) -> None:
    with _lock:
        _cache.pop(user_id, None)


def teaches(user: User, course_id: str | None) -> bool:
    if not course_id:
        return False
    if course_id in my_course_ids(user):
        return True
    # a class added since the list was cached
    return course_id in my_course_ids(user, refresh=True)


def course_of(db: Session, coursework_id: str) -> str | None:
    """The course an assignment belongs to, as recorded from Classroom."""
    for model in (AssignmentInfo, Submission, AnswerKey):
        row = db.query(model.course_id).filter(model.coursework_id == coursework_id).first()
        if row and row[0]:
            return row[0]
    return None


def check_course(user: User, course_id: str) -> None:
    if not teaches(user, course_id):
        raise NoAccess()


def check_coursework(db: Session, user: User, coursework_id: str, course_id: str | None = None) -> str:
    """Raise NoAccess unless the account teaches the assignment's course. Returns the course id.

    course_id: the course the caller says the assignment is in. It must match what is
    recorded; for an assignment never seen before (first fetch), it is the course checked.
    """
    known = course_of(db, coursework_id)
    if known is None:
        if course_id is None:
            raise NoAccess()
        known = course_id
    elif course_id is not None and course_id != known:
        raise NoAccess()
    check_course(user, known)
    return known


def check_submission(db: Session, user: User, submission_id: str) -> Submission:
    sub = db.get(Submission, submission_id)
    if sub is None:
        raise NoAccess()
    check_course(user, sub.course_id)
    return sub


# ---------- FastAPI dependencies ----------

def _http(fn, *args):
    try:
        return fn(*args)
    except NoAccess:
        raise HTTPException(404, "Not found")
    except GoogleExpired:
        raise HTTPException(401, "Google access expired or revoked: visit /auth/login")


def course_access(course_id: str, user: User = Depends(current_user)) -> None:
    _http(check_course, user, course_id)


def coursework_access(coursework_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)) -> None:
    _http(check_coursework, db, user, coursework_id)


def course_coursework_access(course_id: str, coursework_id: str, db: Session = Depends(get_db),
                             user: User = Depends(current_user)) -> None:
    _http(check_coursework, db, user, coursework_id, course_id)


def submission_access(submission_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)) -> None:
    _http(check_submission, db, user, submission_id)


def require_coursework(db: Session, user: User, coursework_id: str, course_id: str | None = None) -> str:
    """For ids that arrive in a request body."""
    return _http(check_coursework, db, user, coursework_id, course_id)


def require_submission(db: Session, user: User, submission_id: str) -> Submission:
    return _http(check_submission, db, user, submission_id)
