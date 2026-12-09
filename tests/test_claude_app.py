"""The Claude app connector over real HTTP, as the Claude desktop app calls it.
Google Classroom is faked; the database and storage are the test ones."""

import io
import json
import os
import socket
import tempfile
import threading
import time

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/test.db")
os.environ.setdefault("WORKER_THREADS", "0")
os.environ.setdefault("STORAGE_DIR", tempfile.mkdtemp())

import httpx  # noqa: E402
import pytest  # noqa: E402
import uvicorn  # noqa: E402
from mcp import Client  # noqa: E402
from PIL import Image  # noqa: E402

from app.auth.router import current_user  # noqa: E402
from app.claude_app import mcp_server  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Grade, Job, Submission, User  # noqa: E402
from app.storage import store  # noqa: E402

RUBRIC = [{"id": "law", "criterion": "States Newton's second law as F = ma", "marks": 2},
          {"id": "calc", "criterion": "Computes the acceleration of 4 m/s^2 with units", "marks": 3}]


def _png(color="white") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (60, 40), color).save(buf, "PNG")
    return buf.getvalue()


def _pdf(pages=2) -> bytes:
    imgs = [Image.new("RGB", (100, 140), c) for c in ("white", "gray", "black")[:pages]]
    buf = io.BytesIO()
    imgs[0].save(buf, "PDF", save_all=True, append_images=imgs[1:])
    return buf.getvalue()


class FakeClassroom:
    def courses(self):
        return [{"id": "c1", "name": "Physics 9"}]

    def coursework(self, course_id):
        return [{"id": "wc1", "title": "Newton quiz", "maxPoints": 5}]

    def get_coursework(self, course_id, coursework_id):
        return {"id": coursework_id, "title": "Newton quiz"}  # created in Classroom, not by the app


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server():
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    t.join(5)


def _user(email) -> int:
    with SessionLocal() as db:
        u = db.query(User).filter_by(email=email).one_or_none() or User(email=email, encrypted_token="")
        db.add(u)
        db.commit()
        return u.id


@pytest.fixture(scope="module")
def links(server):
    """Connector links for two teachers, made through the web app's own endpoint."""
    out = {}
    with httpx.Client(base_url=server) as web:
        for email in ("teacher@example.com", "other@example.com"):
            uid = _user(email)
            app.dependency_overrides[current_user] = lambda uid=uid: SessionLocal().get(User, uid)
            r = web.post("/connector")
            assert r.status_code == 200, r.text
            url = r.json()["url"]
            out[email] = (uid, server + url[url.index("/mcp/"):])
        # teacher 1 saves an answer key with a reference image, in the web app as usual
        uid = out["teacher@example.com"][0]
        app.dependency_overrides[current_user] = lambda: SessionLocal().get(User, uid)
        r = web.post("/courses/c1/assignments/wc1/answer-key",
                     data={"rubric": json.dumps(RUBRIC), "total_marks": "5", "question": "A 2 kg cart, 8 N. Find a.",
                           "reference_answer": "F = ma, so a = 8/2 = 4 m/s^2"},
                     files=[("diagrams", ("ref.png", _png("yellow"), "image/png"))])
        assert r.status_code == 201, r.text
    app.dependency_overrides.pop(current_user, None)

    with SessionLocal() as db:
        for sid, name, status, text, files in [
            ("cs1", "Asha Rao", "turned_in", "F = ma. a = 8/2 = 4 m/s^2", []),
            ("cs2", "Ben Okafor", "late", "", ["pdf"]),
            ("cs3", "Cara Lim", "no_response", "", []),
        ]:
            keys_ = []
            if files:
                keys_ = [store().put(f"submissions/wc1/{sid}/answer.pdf", _pdf(2))]
            db.merge(Submission(id=sid, course_id="c1", coursework_id="wc1", student_id=sid, student_name=name,
                                status=status, text=text, file_paths=keys_, skipped_files=[]))
        db.commit()
    return out


@pytest.fixture(autouse=True)
def fake_google(monkeypatch):
    monkeypatch.setattr(mcp_server._Ctx, "classroom", lambda self: FakeClassroom())


async def call(url, tool, args=None):
    async with Client(url) as c:
        return await c.call_tool(tool, args or {})


def text(res) -> str:
    return "\n".join(getattr(b, "text", "") for b in res.content)


def data(res):
    return res.structured_content.get("result", res.structured_content) if res.structured_content else json.loads(text(res))


FULL = [{"criterion_id": "law", "awarded": 2, "source": "rubric", "match": "equivalent",
         "evidence": "F = ma", "reason": "stated", "needs_review": False},
        {"criterion_id": "calc", "awarded": 3, "source": "rubric", "match": "equivalent",
         "evidence": "a = 8/2 = 4 m/s^2", "reason": "correct with units", "needs_review": False}]


def test_bad_link_is_refused(server):
    r = httpx.post(server + "/mcp/cg_not-a-real-link", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401
    assert httpx.post(server + "/mcp/", json={}).status_code == 401


async def test_connector_flow(links):
    url = links["teacher@example.com"][1]
    async with Client(url) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert {"get_answer_key", "read_submission", "save_grade", "send_grades_to_classroom"} <= names

    assert data(await call(url, "list_classes")) == [{"course_id": "c1", "name": "Physics 9"}]
    a = data(await call(url, "list_assignments", {"course_id": "c1"}))[0]
    assert a["has_answer_key"] and a["submissions_synced"] == 3

    key = await call(url, "get_answer_key", {"coursework_id": "wc1"})
    assert not key.is_error, text(key)
    assert "The teacher's rubric is binding" in text(key) and "id=calc" in text(key)
    assert sum(b.type == "image" for b in key.content) == 1  # the reference image

    subs = data(await call(url, "list_submissions", {"coursework_id": "wc1"}))
    assert subs["to_grade"] == ["Asha Rao", "Ben Okafor"] and subs["not_turned_in"] == ["Cara Lim"]

    res = await call(url, "read_submission", {"submission_id": "cs2"})
    assert "PDF, 2 page(s)" in text(res) and sum(b.type == "image" for b in res.content) == 2
    res = await call(url, "read_submission", {"submission_id": "cs1"})
    assert "a = 8/2 = 4 m/s^2" in text(res)

    res = await call(url, "save_grade", {"submission_id": "cs1", "criteria": FULL[:1]})
    assert res.is_error and "skipped" in text(res)
    res = await call(url, "save_grade", {"submission_id": "cs1", "criteria": FULL, "feedback": "Clear and correct."})
    assert not res.is_error, text(res)
    assert data(res)["score"] == 5 and data(res)["approved"]

    flagged = [dict(FULL[0]), dict(FULL[1], awarded=9, needs_review=True, reason="units unreadable")]
    res = await call(url, "save_grade", {"submission_id": "cs2", "criteria": flagged})
    d = data(res)
    assert d["score"] == 5 and not d["approved"]  # 9 clamped to 3
    assert any("units unreadable" in r for r in d["review_reasons"])

    g = data(await call(url, "list_grades", {"coursework_id": "wc1"}))
    assert [r["student"] for r in g["waiting_for_teacher"]] == ["Ben Okafor"]

    d = data(await call(url, "approve_grade", {"submission_id": "cs2", "score": 3.5}))
    assert d["approved"] and d["score"] == 3.5

    d = data(await call(url, "send_grades_to_classroom", {"course_id": "c1", "coursework_id": "wc1"}))
    assert d["method"] == "gradebook" and d["assignment_column"] == "Newton quiz"
    assert {x["student"]: x["score"] for x in d["grades"]} == {"Asha Rao": 5, "Ben Okafor": 3.5}

    with SessionLocal() as db:  # the web app sees Claude's grades
        g = db.query(Grade).filter_by(submission_id="cs1").one()
        assert g.model == "Claude (Claude app)" and g.feedback == "Clear and correct."


async def test_teachers_are_kept_apart(links):
    uid, _ = links["teacher@example.com"]
    other_url = links["other@example.com"][1]
    with SessionLocal() as db:
        job = Job(kind="sync", ref="wc1", label="fetch", user_id=uid, status="done")
        db.add(job)
        db.commit()
        job_id = job.id
    res = await call(other_url, "check_progress", {"job_id": job_id, "wait_seconds": 0})
    assert res.is_error and "No such job" in text(res)
    res = await call(links["teacher@example.com"][1], "check_progress", {"job_id": job_id, "wait_seconds": 0})
    assert not res.is_error, text(res)


def test_new_link_replaces_old(links, server):
    uid, old = links["other@example.com"]
    with httpx.Client(base_url=server) as web:
        app.dependency_overrides[current_user] = lambda: SessionLocal().get(User, uid)
        try:
            assert web.get("/connector").json()["connected"]
            web.post("/connector")
        finally:
            app.dependency_overrides.pop(current_user, None)
    r = httpx.post(old, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401


def test_server_grading_blocked_in_claude_app_mode(links, server, monkeypatch):
    monkeypatch.setattr(get_settings(), "llm_provider", "claude_app")
    uid = links["teacher@example.com"][0]
    with httpx.Client(base_url=server) as web:
        app.dependency_overrides[current_user] = lambda: SessionLocal().get(User, uid)
        try:
            r = web.post("/grades/batch", json={"coursework_id": "wc1"})
        finally:
            app.dependency_overrides.pop(current_user, None)
    assert r.status_code == 409 and "Claude app" in r.json()["detail"]
