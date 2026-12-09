"""The shared job queue: fetching, grading and recovery, with fakes for Google and the LLM."""

import os
import tempfile
from datetime import datetime, timedelta, timezone

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/test.db")
os.environ.setdefault("STORAGE_DIR", tempfile.mkdtemp())
os.environ["WORKER_THREADS"] = "0"

from PIL import Image  # noqa: E402

import app.jobs_registry as reg  # noqa: E402
from app import workqueue  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.models import AnswerKey, Grade, Job, Submission, User  # noqa: E402
from app.storage import store  # noqa: E402

init_db()
DOWNLOADS = []
FAIL_ONCE = {"f2"}


class FakeClassroom:
    def students(self, course_id):
        return {f"u{i}": f"Student {i}" for i in range(4)}

    def submissions(self, course_id, cw):
        subs = [{"id": f"{cw}-s{i}", "userId": f"u{i}", "state": "TURNED_IN",
                 "assignmentSubmission": {"attachments": [{"driveFile": {"id": f"f{i}"}}]}} for i in range(3)]
        return subs + [{"id": f"{cw}-s3", "userId": "u3", "state": "CREATED"}]

    def download(self, fid, dest):
        DOWNLOADS.append(fid)
        if fid in FAIL_ONCE:
            FAIL_ONCE.discard(fid)
            raise RuntimeError("drive 500")
        dest.mkdir(parents=True, exist_ok=True)
        p = dest / f"{fid}.jpg"
        Image.new("RGB", (3000, 4000), "white").save(p)
        return p


def _user(db):
    u = db.query(User).filter_by(email="q@example.com").first() or User(email="q@example.com", encrypted_token="")
    db.add(u)
    db.commit()
    return u


def _drain(db):
    while workqueue.run_one(db):
        pass


def test_sync_fans_out_saves_to_storage_and_resumes(monkeypatch):
    monkeypatch.setattr(reg, "_client", lambda db, job: FakeClassroom())
    DOWNLOADS.clear()
    with SessionLocal() as db:
        u = _user(db)
        parent = workqueue.enqueue(db, "sync", ref="cwA", user_id=u.id, payload={"course_id": "c", "coursework_id": "cwA"})
        _drain(db)
        prog = workqueue.progress(db, db.get(Job, parent.id))
        assert prog["status"] == "done" and prog["total"] == 4 and prog["done"] == 4
        s0 = db.get(Submission, "cwA-s0")
        assert s0.student_name == "Student 0" and len(s0.file_paths) == 1
        assert store().exists(s0.file_paths[0])  # page is in shared storage, not a temp dir
        assert "download failed" in db.get(Submission, "cwA-s2").skipped_files[0]
        assert db.get(Submission, "cwA-s3").status == "no_response"

        # Fetch again: finished students are skipped, the failed download is retried.
        DOWNLOADS.clear()
        again = workqueue.enqueue(db, "sync", ref="cwA", user_id=u.id, payload={"course_id": "c", "coursework_id": "cwA"})
        _drain(db)
        assert DOWNLOADS == ["f2"]
        assert db.get(Submission, "cwA-s2").skipped_files == []
        assert workqueue.progress(db, db.get(Job, again.id))["done"] == 4


def test_active_sync_is_reused():
    with SessionLocal() as db:
        u = _user(db)
        a = workqueue.enqueue(db, "sync", ref="cwB", user_id=u.id, payload={})
        assert workqueue.active_group(db, "sync", "cwB").id == a.id
        workqueue.cancel(db, a)
        assert workqueue.active_group(db, "sync", "cwB") is None


def test_grade_jobs_use_the_grader(monkeypatch):
    import app.grading.router as gr
    from tests.test_core import FakeLLM

    from app.grading.grader import grade
    from tests.test_core import crit
    from app.schemas import ScoreResult

    fake = FakeLLM(ScoreResult(criteria=[crit("def", 2), crit("app", 3)]))
    monkeypatch.setattr(gr, "grade", lambda key, sub, **kw: grade(key, sub, provider=fake, **kw))
    with SessionLocal() as db:
        u = _user(db)
        db.add(AnswerKey(course_id="c", coursework_id="cwG", total_marks=5, min_marks=0, diagram_paths=[], warnings=[],
                         rubric=[{"id": "def", "criterion": "Defines F = ma", "marks": 2},
                                 {"id": "app", "criterion": "Applies it", "marks": 3}]))
        db.add(Submission(id="g1", course_id="c", coursework_id="cwG", student_id="u", student_name="A",
                          status="turned_in", text="F = ma", file_paths=[], skipped_files=[]))
        parent = Job(kind="group", ref="grade:cwG", user_id=u.id, status="done")
        db.add(parent)
        db.commit()
        workqueue.enqueue(db, "grade", ref="cwG", label="A", user_id=u.id, group_id=parent.id,
                          payload={"coursework_id": "cwG", "submission_id": "g1"})
        _drain(db)
        assert db.query(Grade).filter_by(submission_id="g1").one().score is not None
        assert workqueue.progress(db, parent)["status"] == "done"


def test_failed_job_records_error():
    with SessionLocal() as db:
        u = _user(db)
        j = workqueue.enqueue(db, "grade", user_id=u.id, payload={"coursework_id": "nope", "submission_id": "x"})
        _drain(db)
        db.refresh(j)
        assert j.status == "failed" and "No answer key" in j.error


def test_stale_running_job_is_requeued():
    with SessionLocal() as db:
        j = Job(kind="sync_one", status="running", attempts=1, payload={},
                heartbeat_at=datetime.now(timezone.utc) - timedelta(hours=1))
        db.add(j)
        db.commit()
        workqueue._requeue_stale(db)
        db.refresh(j)
        assert j.status == "queued"
        db.delete(j)
        db.commit()


def test_supabase_store_round_trip():
    import httpx

    from app.storage import FileMissing, SupabaseStore

    objects, seen = {}, []

    def fake(req: httpx.Request):
        seen.append((req.method, req.url.path, req.headers.get("authorization")))
        path = req.url.path
        if path.endswith("/storage/v1/bucket"):
            return httpx.Response(409, json={"error": "exists"})
        key = path.split("/object/grader-files/", 1)[1]
        if req.method == "POST":
            objects[key] = req.content
            return httpx.Response(200, json={"Key": key})
        if key not in objects:
            return httpx.Response(400, json={"error": "not_found"})
        return httpx.Response(200, content=b"" if req.method == "HEAD" else objects[key])

    assert SupabaseStore("https://p.supabase.co/rest/v1/", "k", "b", transport=httpx.MockTransport(fake)).base == "https://p.supabase.co/storage/v1"
    seen.clear()
    st = SupabaseStore("https://proj.supabase.co/", "svc", "grader-files", transport=httpx.MockTransport(fake))
    assert st.put("submissions/w/s/p.jpg", b"jpeg") == "submissions/w/s/p.jpg"
    assert st.get("submissions/w/s/p.jpg") == b"jpeg"
    assert st.exists("submissions/w/s/p.jpg") and not st.exists("nope.jpg")
    try:
        st.get("nope.jpg")
        raise AssertionError("expected FileMissing")
    except FileMissing:
        pass
    assert all(auth == "Bearer svc" for _, _, auth in seen)


def test_quota_error_pauses_grading_instead_of_failing(monkeypatch):
    import app.grading.router as gr
    from app.grading.providers import RateLimited

    def out_of_quota(key, sub, **kw):
        raise RateLimited("Gemini daily free quota used up", 3600, True)

    monkeypatch.setattr(gr, "grade", out_of_quota)
    with SessionLocal() as db:
        u = _user(db)
        db.add(AnswerKey(course_id="c", coursework_id="cwQ", total_marks=2, min_marks=0, diagram_paths=[], warnings=[],
                         rubric=[{"id": "a", "criterion": "Defines F = ma", "marks": 2}]))
        for i in range(3):
            db.add(Submission(id=f"q{i}", course_id="c", coursework_id="cwQ", student_id="u", student_name=f"Q{i}",
                              status="turned_in", text="F = ma", file_paths=[], skipped_files=[]))
        parent = Job(kind="group", ref="grade:cwQ", user_id=u.id, status="done")
        db.add(parent)
        db.commit()
        for i in range(3):
            db.add(Job(kind="grade", ref="cwQ", label=f"Q{i}", user_id=u.id, group_id=parent.id,
                       payload={"coursework_id": "cwQ", "submission_id": f"q{i}"}))
        db.commit()
        _drain(db)  # first job hits the quota; the others are held, nothing fails
        jobs = db.query(Job).filter_by(group_id=parent.id).all()
        assert all(j.status == "queued" and j.run_after is not None for j in jobs)
        assert all(j.attempts == 0 for j in jobs)
        p = workqueue.progress(db, parent)
        assert p["status"] == "running" and p["waiting"] == 3 and p["failed"] == []
        assert "daily free quota" in p["wait_reason"] and p["resume_at"]

        # Once the wait is over, the jobs run.
        for j in jobs:
            j.run_after = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
        from tests.test_core import FakeLLM, crit
        from app.grading.grader import grade
        from app.schemas import ScoreResult
        fake = FakeLLM(*[ScoreResult(criteria=[crit("a", 2)]) for _ in range(3)])
        monkeypatch.setattr(gr, "grade", lambda key, sub, **kw: grade(key, sub, provider=fake, **kw))
        _drain(db)
        assert workqueue.progress(db, parent)["status"] == "done" and fake.calls == 3


def test_rate_limit_parsing():
    from datetime import datetime, timezone

    from app.grading.providers import rate_limit_info, seconds_until_pacific_midnight

    daily = "429 RESOURCE_EXHAUSTED ... quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier ... 'retryDelay': '41s'"
    assert rate_limit_info(daily) == (41.0, True)
    assert rate_limit_info("429 per minute limit") == (None, False)
    # 23:00 Pacific (07:00 UTC next day in winter) → about an hour to reset
    secs = seconds_until_pacific_midnight(datetime(2026, 12, 8, 7, 0, tzinfo=timezone.utc))
    assert 3600 <= secs <= 3600 + 180
