"""The storage page: usage, the warning level, and removing an assignment's stored data."""

import os
import tempfile

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/test.db")
os.environ.setdefault("WORKER_THREADS", "0")
os.environ.setdefault("STORAGE_DIR", tempfile.mkdtemp())

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import storage_admin  # noqa: E402
from app.auth.router import current_user, google_credentials  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.grading.grader import grade  # noqa: E402
from app.grading.providers import GradingError  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    AnswerKey, AssignmentInfo, ClusterRun, FileSize, Grade, Job, Submission, SubmissionEmbedding, UsageEvent, User,
)
from app.storage import SupabaseStore, store  # noqa: E402

init_db()

CW, OTHER = "st-cw", "st-other"


class FakeClassroom:
    def __init__(self, creds):
        pass

    def courses(self):
        return [{"id": "st-c", "name": "Physics 9"}]


@pytest.fixture
def client(monkeypatch):
    db = SessionLocal()
    for cw in (CW, OTHER):
        if db.get(Submission, f"{cw}-s1"):
            storage_admin.remove_assignment(db, cw, "all")
    user = db.query(User).filter_by(email="st@example.com").first() or User(email="st@example.com", encrypted_token="")
    db.add(user)
    db.commit()
    uid = user.id
    for cw, course in ((CW, "st-c"), (OTHER, "st-elsewhere")):
        key = AnswerKey(course_id=course, coursework_id=cw, total_marks=2,
                        rubric=[{"id": "c1", "criterion": "x", "marks": 2}], diagram_paths=[])
        db.add(key)
        db.flush()
        for i in (1, 2):
            path = store().put(f"submissions/{cw}/{cw}-s{i}/p1.jpg", b"x" * 1000)
            storage_admin.remember_size(db, path, 1000)
            db.add(Submission(id=f"{cw}-s{i}", course_id=course, coursework_id=cw, student_id=str(i),
                              student_name=f"Student {i}", status="turned_in", file_paths=[path]))
            db.flush()
            db.add(Grade(submission_id=f"{cw}-s{i}", answer_key_id=key.id, score=2, max_marks=2, normalized=2,
                         breakdown=[], approved=True))
            db.add(SubmissionEmbedding(submission_id=f"{cw}-s{i}", coursework_id=cw, page_number=-1, modality="image",
                                       content_hash="h", embedding_model="m", dims=4, preprocessing_version="v",
                                       vector=[1, 0, 0, 0]))
        db.add(ClusterRun(coursework_id=cw, answer_key_id=key.id, embedding_model="m", preprocessing_version="v",
                          method="threshold", threshold=0.9, clusters=[], outliers=[]))
        db.add(UsageEvent(coursework_id=cw, kind="grade"))
    db.add(AssignmentInfo(coursework_id=CW, course_id="st-c", title="Newton quiz"))
    db.commit()
    monkeypatch.setattr(storage_admin, "_my_courses", lambda creds: {c["id"]: c["name"] for c in FakeClassroom(creds).courses()})
    app.dependency_overrides[current_user] = lambda: SessionLocal().get(User, uid)
    app.dependency_overrides[google_credentials] = lambda: object()
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(current_user, None)
        app.dependency_overrides.pop(google_credentials, None)


def test_page_lists_only_my_assignments_with_sizes(client):
    r = client.get("/storage").json()
    rows = {a["coursework_id"]: a for a in r["assignments"]}
    assert OTHER not in rows  # another teacher's class
    a = rows[CW]
    assert (a["title"], a["course"], a["turned_in"], a["graded"], a["approved"]) == ("Newton quiz", "Physics 9", 2, 2, 2)
    assert a["student_files_bytes"] == 2000 and a["database_bytes"] > 0
    assert r["database"]["used"] > 0 and r["files"]["used"] >= 4000 and r["level"] == "ok"


def test_warning_level(client, monkeypatch):
    used = client.get("/storage/summary").json()["files"]["used"]
    monkeypatch.setattr(get_settings(), "files_limit_mb", used / 0.97 / 2**20)
    r = client.get("/storage/summary").json()
    assert r["files"]["level"] == "full" and r["level"] == "full"
    monkeypatch.setattr(get_settings(), "files_limit_mb", used / 0.85 / 2**20)
    assert client.get("/storage/summary").json()["level"] == "warn"


def test_remove_files_keeps_grades_and_blocks_grading(client):
    r = client.delete(f"/storage/assignments/{CW}?scope=files")
    assert r.status_code == 200, r.text
    assert r.json()["bytes_freed"] == 2000 and r.json()["files_deleted"] == 2
    db = SessionLocal()
    sub = db.get(Submission, f"{CW}-s1")
    assert sub.file_paths == [] and sub.files_removed
    assert not store().exists(f"submissions/{CW}/{CW}-s1/p1.jpg")
    assert db.query(Grade).filter_by(submission_id=f"{CW}-s1").count() == 1  # grades stay
    assert db.query(AnswerKey).filter_by(coursework_id=CW).count() == 1
    assert db.query(SubmissionEmbedding).filter_by(coursework_id=CW).count() == 0
    assert db.query(ClusterRun).filter_by(coursework_id=CW).count() == 0
    assert db.get(FileSize, f"submissions/{CW}/{CW}-s1/p1.jpg") is None
    # grading it now would mark an empty answer: refuse instead
    key = db.query(AnswerKey).filter_by(coursework_id=CW).first()
    with pytest.raises(GradingError, match="fetch the submissions"):
        grade(key, sub, provider=object())
    # the other teacher's assignment is untouched
    assert store().exists(f"submissions/{OTHER}/{OTHER}-s1/p1.jpg")
    row = {a["coursework_id"]: a for a in client.get("/storage").json()["assignments"]}[CW]
    assert row["files_removed"] == 2 and row["student_files_bytes"] == 0


def test_delete_everything(client):
    assert client.delete(f"/storage/assignments/{CW}?scope=all").status_code == 200
    db = SessionLocal()
    assert db.query(Submission).filter_by(coursework_id=CW).count() == 0
    assert db.query(AnswerKey).filter_by(coursework_id=CW).count() == 0
    assert db.query(UsageEvent).filter_by(coursework_id=CW).count() == 0
    assert db.get(AssignmentInfo, CW) is None
    assert CW not in {a["coursework_id"] for a in client.get("/storage").json()["assignments"]}


def test_refuses_other_teachers_and_busy_assignments(client):
    assert client.delete(f"/storage/assignments/{OTHER}?scope=all").status_code == 403
    assert client.delete("/storage/assignments/nothing-here").status_code == 404
    assert client.delete(f"/storage/assignments/{CW}?scope=bad").status_code == 422
    db = SessionLocal()
    job = Job(kind="grade", ref=CW, status="running")
    db.add(job)
    db.commit()
    try:
        assert client.delete(f"/storage/assignments/{CW}?scope=files").status_code == 409
    finally:
        db.delete(job)
        db.commit()


def test_supabase_size_and_delete():
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.method, req.url.path, req.content))
        if req.method == "HEAD":
            return httpx.Response(200, headers={"content-length": "1234"})
        return httpx.Response(200, json=[])

    s = SupabaseStore("https://x.supabase.co", "k", "b", transport=httpx.MockTransport(handler))
    assert s.size("a/b.jpg") == 1234
    s.delete(["a/b.jpg", "a/c.jpg"])
    method, path, body = seen[-1]
    assert (method, path) == ("DELETE", "/storage/v1/object/b") and b'"prefixes"' in body and b"a/c.jpg" in body


def test_file_names_supabase_rejects_are_made_safe():
    from app.storage import safe_key

    name = "submissions/871/Cg4I/1QCY_29 July 2026: Solve using Laplace Transform (Jul 30, 2026 at 11:44 PM).pdf"
    k = safe_key(name)
    assert k.startswith("submissions/871/Cg4I/1QCY_29_July_2026") and k.endswith("PM.pdf")
    assert all(c.isalnum() or c in "/._-" for c in k)
    assert safe_key("a/TapScanner 30-07-2026-22꞉38.pdf") == "a/TapScanner_30-07-2026-2238.pdf"
    seen = []

    def handler(req):
        seen.append(req.url.path)
        return httpx.Response(200, json={})

    s = SupabaseStore("https://x.supabase.co", "k", "b", transport=httpx.MockTransport(handler))
    assert s.put(name, b"x") == k and seen[-1] == f"/storage/v1/object/b/{k}"
    assert store().put(name, b"y") == k and store().get(k) == b"y"
