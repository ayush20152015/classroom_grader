"""Endpoint tests with a temp SQLite DB and a signed-in fake user."""

import json
import os
import tempfile

os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/test.db"
os.environ["WORKER_THREADS"] = "0"
os.environ["STORAGE_DIR"] = tempfile.mkdtemp()

from fastapi.testclient import TestClient  # noqa: E402

from app.auth.router import current_user  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Grade, Submission, User  # noqa: E402

RUBRIC = [{"id": "def", "criterion": "Defines Newton's second law with formula", "marks": 2},
          {"id": "app", "criterion": "Applies the law to the numeric problem", "marks": 3}]


def _client():
    c = TestClient(app)
    c.__enter__()  # runs lifespan → creates tables
    with SessionLocal() as db:
        u = db.query(User).first() or User(email="teacher@example.com", encrypted_token="")
        db.add(u)
        db.commit()
        uid = u.id
    app.dependency_overrides[current_user] = lambda: SessionLocal().get(User, uid)
    return c


client = _client()


def _png() -> bytes:
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (50, 50), "white").save(buf, "PNG")
    return buf.getvalue()


def test_answer_key_rejects_non_image():
    r = client.post("/courses/c1/assignments/w9/answer-key",
                    data={"rubric": json.dumps(RUBRIC), "total_marks": "5"},
                    files=[("diagrams", ("x.png", b"not really a png", "image/png"))])
    assert r.status_code == 422


def test_health():
    assert client.get("/health").json() == {"ok": True}


def test_unauthenticated_is_401():
    app.dependency_overrides.clear()
    try:
        assert client.post("/grades/batch", json={"coursework_id": "x"}).status_code == 401
    finally:
        globals()["client"] = _client()


def test_answer_key_rejects_bad_totals():
    r = client.post("/courses/c1/assignments/w1/answer-key",
                    data={"rubric": json.dumps(RUBRIC), "total_marks": "10"})
    assert r.status_code == 422
    assert "Marks sum to 5" in r.json()["detail"]["errors"][0]


def test_answer_key_accepts_and_warns():
    rubric = RUBRIC + [{"id": "x", "criterion": "Explains well", "marks": 1}]
    r = client.post("/courses/c1/assignments/w1/answer-key",
                    data={"rubric": json.dumps(rubric), "total_marks": "6"},
                    files=[("diagrams", ("ref.png", _png(), "image/png"))])
    assert r.status_code == 201, r.text
    assert len(r.json()["warnings"]) == 1


def test_approve_with_override_renormalizes():
    key_id = client.post("/courses/c1/assignments/w2/answer-key",
                         data={"rubric": json.dumps(RUBRIC), "total_marks": "5"}).json()["key_id"]
    with SessionLocal() as db:
        db.add(Submission(id="s1", course_id="c1", coursework_id="w2", student_id="u1",
                          student_name="Asha", status="turned_in"))
        db.flush()
        db.add(Grade(submission_id="s1", answer_key_id=key_id, score=2, max_marks=5, normalized=0.4,
                     breakdown=[], needs_review=True, approved=False, review_reasons=["x"]))
        db.commit()

    assert [g["student"] for g in client.get("/grades/review/w2").json()] == ["Asha"]
    r = client.post("/grades/s1/approve", json={"score": 4})
    assert r.json() == {"ok": True, "score": 4}
    assert client.get("/grades/review/w2").json() == []
    with SessionLocal() as db:
        assert db.query(Grade).filter_by(submission_id="s1").one().normalized == 0.8


def test_live_publish_requires_dry_run_first():
    r = client.post("/publish", json={"course_id": "c1", "coursework_id": "w2", "mode": "live"})
    assert r.status_code == 409


def test_publish_without_browser_lists_grades_to_enter(monkeypatch):
    """On a server without Playwright (Render), Classroom-created assignments must not
    fail: the job finishes with the grades to type into the gradebook, plus the CSV."""
    from app.models import PublishJob
    from app.publisher import jobs

    class FakeClassroom:
        def __init__(self, creds): pass
        def get_coursework(self, course_id, coursework_id):
            return {"id": coursework_id, "title": "Hand-made quiz"}  # not associatedWithDeveloper

    monkeypatch.setattr(jobs, "ClassroomClient", FakeClassroom)
    monkeypatch.setattr(jobs, "fresh", lambda c: c)
    monkeypatch.setattr(jobs, "decrypt_credentials", lambda t: None)
    monkeypatch.setattr(jobs, "browser_available", lambda: False)
    monkeypatch.setattr(jobs, "publish_browser", lambda *a, **k: (_ for _ in ()).throw(AssertionError("browser used")))

    with SessionLocal() as db:
        uid = db.query(User).first().id
        db.add_all([
            Submission(id="pm1", course_id="c9", coursework_id="w9", student_id="u1", student_name="Asha Rao", status="turned_in"),
            Submission(id="pm2", course_id="c9", coursework_id="w9", student_id="u2", student_name="Ben Okafor", status="turned_in"),
        ])
        db.flush()
        common = dict(answer_key_id=1, max_marks=10, breakdown=[])  # SQLite doesn't enforce the FK
        db.add_all([Grade(submission_id="pm1", score=9, normalized=0.9, approved=True, **common),
                    Grade(submission_id="pm2", score=6, normalized=0.6, approved=False, **common)])
        job = PublishJob(user_id=uid, course_id="c9", coursework_id="w9", mode="dry_run")
        db.add(job)
        db.commit()
        job_id = job.id

    jobs.run_job(job_id)

    r = client.get(f"/publish/{job_id}").json()
    assert r["status"] == "done", r["error"]
    assert r["method"] == "manual"
    assert r["gradebook_url"].startswith("https://classroom.google.com/")
    assert r["csv_url"]
    by = {x["student"]: x for x in r["results"]}
    assert by["Asha Rao"]["result"] == "enter_by_hand" and by["Asha Rao"]["score"] == 9
    assert by["Ben Okafor"]["result"] == "skipped"
    assert b"Asha Rao" in client.get(r["csv_url"]).content
