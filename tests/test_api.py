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


def _fake_classroom_jobs(monkeypatch):
    from app.publisher import jobs

    class FakeClassroom:
        def __init__(self, creds): pass
        def get_coursework(self, course_id, coursework_id):
            return {"id": coursework_id, "title": "Hand-made quiz"}  # not associatedWithDeveloper

    monkeypatch.setattr(jobs, "ClassroomClient", FakeClassroom)
    monkeypatch.setattr(jobs, "fresh", lambda c: c)
    monkeypatch.setattr(jobs, "decrypt_credentials", lambda t: None)
    monkeypatch.setattr(jobs, "browser_available", lambda: False)
    monkeypatch.setattr(jobs, "publish_browser", lambda *a, **k: (_ for _ in ()).throw(AssertionError("browser used on the server")))
    return jobs


def _seed_publish(course="c9", work="w9", prefix="pm", mode="dry_run"):
    from app.models import PublishJob
    with SessionLocal() as db:
        uid = db.query(User).first().id
        if db.get(Submission, f"{prefix}1") is None:
            db.add_all([
                Submission(id=f"{prefix}1", course_id=course, coursework_id=work, student_id="u1", student_name="Asha Rao", status="turned_in"),
                Submission(id=f"{prefix}2", course_id=course, coursework_id=work, student_id="u2", student_name="Ben Okafor", status="turned_in"),
            ])
            db.flush()
            common = dict(answer_key_id=1, max_marks=10, breakdown=[])  # SQLite doesn't enforce the FK
            db.add_all([Grade(submission_id=f"{prefix}1", score=9, normalized=0.9, approved=True, **common),
                        Grade(submission_id=f"{prefix}2", score=6, normalized=0.6, approved=False, **common)])
        job = PublishJob(user_id=uid, course_id=course, coursework_id=work, mode=mode)
        db.add(job)
        db.commit()
        return job.id


def test_publish_on_server_waits_for_the_helper(monkeypatch):
    """On a server without Playwright (Render), Classroom-created assignments don't
    fail: the job waits for the helper, listing the grades and the CSV meanwhile."""
    jobs = _fake_classroom_jobs(monkeypatch)
    job_id = _seed_publish()
    jobs.run_job(job_id)

    r = client.get(f"/publish/{job_id}").json()
    assert r["status"] == "waiting_for_helper", r["error"]
    assert r["method"] == "helper"
    assert r["gradebook_url"].startswith("https://classroom.google.com/")
    by = {x["student"]: x for x in r["results"]}
    assert by["Asha Rao"]["result"] == "waiting" and by["Asha Rao"]["score"] == 9
    assert by["Ben Okafor"]["result"] == "skipped"
    assert b"Asha Rao" in client.get(r["csv_url"]).content

    client.post(f"/publish/{job_id}/cancel")  # a waiting job can be cancelled
    assert client.get(f"/publish/{job_id}").json()["status"] == "cancelled"


def test_helper_claims_publishes_and_reports(monkeypatch):
    jobs = _fake_classroom_jobs(monkeypatch)
    connector = client.post("/connector").json()["url"]

    assert client.get("/helper/key").json() == {"connected": False, "online": False}
    k = client.post("/helper/key").json()
    key = k["key"]
    assert key.startswith("cgh_") and key in k["mac"] and key in k["windows"]
    assert client.get("/helper/install.sh").text.count("/helper/classroom-grader-helper.pyz") >= 2
    assert "__SERVER__" not in client.get("/helper/install.ps1").text
    # the connector link keeps working: different kinds of key
    assert client.get("/connector").json()["connected"]
    assert client.get("/helper/next", headers={"Authorization": "Bearer " + connector.rsplit("/", 1)[1]}).status_code == 401

    auth = {"Authorization": f"Bearer {key}"}
    assert client.get("/helper/next", headers={"Authorization": "Bearer cgh_nope"}).status_code == 401
    assert client.get("/helper/ping", headers=auth).json()["email"] == "teacher@example.com"
    assert client.get("/helper/key").json()["online"]

    job_id = _seed_publish(course="c8", work="w8", prefix="hp")
    jobs.run_job(job_id)
    job = client.get("/helper/next", headers=auth).json()
    assert job["job_id"] == job_id and job["assignment_title"] == "Hand-made quiz" and job["mode"] == "dry_run"
    assert job["grades"] == [{"submission_id": "hp1", "student": "Asha Rao", "score": 9}]
    assert client.get("/helper/next", headers=auth).status_code == 204  # claimed once
    assert client.get(f"/publish/{job_id}").json()["status"] == "running"

    res = [{"submission_id": "hp1", "student": "Asha Rao", "score": 9, "result": "would_write",
            "detail": "cell found, currently 'empty'", "screenshot": "", "extra": "dropped"}]
    assert client.post(f"/helper/jobs/{job_id}/result", headers=auth, json={"status": "done", "results": res}).json()["ok"]
    r = client.get(f"/publish/{job_id}").json()
    assert r["status"] == "done"
    assert [x["result"] for x in r["results"]] == ["would_write", "skipped"]
    assert "extra" not in r["results"][0]
    # reporting twice is refused
    assert client.post(f"/helper/jobs/{job_id}/result", headers=auth, json={"status": "done"}).status_code == 409

    # a new key cuts off the old one
    client.post("/helper/key")
    client.delete("/connector")
    assert client.get("/helper/ping", headers=auth).status_code == 401
    client.delete("/helper/key")
    assert client.get("/helper/key").json()["connected"] is False


def test_helper_cannot_touch_other_teachers_jobs(monkeypatch):
    from app.claude_app import keys
    from app.models import PublishJob
    jobs = _fake_classroom_jobs(monkeypatch)
    job_id = _seed_publish(course="c7", work="w7", prefix="ot")
    jobs.run_job(job_id)
    with SessionLocal() as db:
        other = User(email="other@example.com", encrypted_token="")
        db.add(other)
        db.commit()
        other_key = keys.create(db, other, "helper")
    auth = {"Authorization": f"Bearer {other_key}"}
    assert client.get("/helper/next", headers=auth).status_code == 204
    assert client.post(f"/helper/jobs/{job_id}/result", headers=auth, json={"status": "done"}).status_code == 404
    with SessionLocal() as db:
        assert db.get(PublishJob, job_id).status == "waiting_for_helper"
        db.query(PublishJob).filter_by(id=job_id).update({"status": "cancelled"})  # don't leak into other tests
        db.commit()


def test_helper_download_runs_on_its_own(tmp_path):
    """The .pyz must run with only the standard library (+ Playwright, imported lazily)."""
    import subprocess
    import sys
    pyz = tmp_path / "helper.pyz"
    pyz.write_bytes(client.get("/helper/classroom-grader-helper.pyz").content)
    out = subprocess.run([sys.executable, "-I", str(pyz), "--help"], capture_output=True, text=True, cwd=tmp_path)
    assert out.returncode == 0, out.stderr
    assert "setup" in out.stdout and "run" in out.stdout
    check = "import sys; sys.path.insert(0, sys.argv[1]); import app.publisher.browser_writer as b; print(b.publish_browser.__name__)"
    out = subprocess.run([sys.executable, "-I", "-c", check, str(pyz)], capture_output=True, text=True, cwd=tmp_path)
    assert out.returncode == 0 and "publish_browser" in out.stdout, out.stderr


def test_index_loads_fresh_script_after_each_deploy():
    r = client.get("/")
    assert r.headers["cache-control"] == "no-cache"
    assert '/static/app.js?v=' in r.text and '/static/styles.css?v=' in r.text


def test_helper_sends_what_it_saw(monkeypatch):
    jobs = _fake_classroom_jobs(monkeypatch)
    key = client.post("/helper/key").json()["key"]
    auth = {"Authorization": f"Bearer {key}"}
    job_id = _seed_publish(course="c6", work="w6", prefix="dg")
    jobs.run_job(job_id)
    assert client.get("/helper/next", headers=auth).json()["job_id"] == job_id

    png = b"\x89PNG\r\n\x1a\nfake"
    up = lambda name, data, a=auth: client.post(f"/helper/jobs/{job_id}/diagnostic?name={name}", content=data, headers=a)
    assert up("assignment_page.png", png).status_code == 200
    assert up("assignment_page.txt", b"URL: https://classroom.google.com/...").status_code == 200
    assert up("../../etc/passwd", b"x").status_code == 400
    assert up("grades_page.png", b"x" * 3_000_001).status_code == 413
    client.post(f"/helper/jobs/{job_id}/result", headers=auth,
                json={"status": "failed", "error": "LookupError: Assignment page: no grade boxes found. Grades page: …"})

    r = client.get(f"/publish/{job_id}").json()
    assert r["status"] == "failed" and r["error"].startswith("LookupError: Assignment page")
    names = {d["name"]: d["url"] for d in r["diagnostics"]}
    assert set(names) == {"assignment_page.png", "assignment_page.txt"}
    got = client.get(names["assignment_page.png"])
    assert got.content == png and got.headers["content-type"] == "image/png"
    assert client.get(names["assignment_page.txt"]).text.startswith("URL:")

    # the served helper carries a build id
    import io, zipfile
    main = zipfile.ZipFile(io.BytesIO(client.get("/helper/classroom-grader-helper.pyz").content)).read("__main__.py").decode()
    assert 'BUILD = "dev"' not in main and 'BUILD = "' in main
    client.delete("/helper/key")
