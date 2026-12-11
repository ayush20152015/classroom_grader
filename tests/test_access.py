"""A teacher reaches only the classes they teach: web app and Claude connector."""
import os
import tempfile

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/test.db")
os.environ.setdefault("WORKER_THREADS", "0")
os.environ.setdefault("STORAGE_DIR", tempfile.mkdtemp())

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from app import access  # noqa: E402
from app.auth.router import current_user  # noqa: E402
from app.claude_app import mcp_server  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AnswerKey, AssignmentInfo, Grade, Submission, User  # noqa: E402

init_db()
TEACHES = {"alice@school.test": {"cA"}, "bob@school.test": {"cB"}}


def _user(email: str) -> int:
    with SessionLocal() as db:
        u = db.query(User).filter_by(email=email).one_or_none() or User(email=email, encrypted_token="")
        db.add(u)
        db.commit()
        return u.id


@pytest.fixture
def world(monkeypatch):
    """Alice teaches cA (assignment wA, one graded student); Bob teaches cB only."""
    monkeypatch.setattr(access, "_fetch_course_ids", lambda user: frozenset(TEACHES[user.email]))
    ids = {e: _user(e) for e in TEACHES}
    with SessionLocal() as db:
        if db.get(Submission, "sA") is None:
            db.add(AssignmentInfo(coursework_id="wA", course_id="cA", title="Ohm's law"))
            key = AnswerKey(course_id="cA", coursework_id="wA", total_marks=5,
                            rubric=[{"id": "c1", "criterion": "V = IR", "marks": 5}], diagram_paths=[])
            db.add(key)
            db.flush()
            db.add(Submission(id="sA", course_id="cA", coursework_id="wA", student_id="1", student_name="Asha",
                              status="turned_in", text="V = IR", file_paths=[]))
            db.flush()
            db.add(Grade(submission_id="sA", answer_key_id=key.id, score=4, max_marks=5, normalized=4,
                         breakdown=[], approved=False, feedback="Good"))
            db.commit()
        g = db.query(Grade).filter_by(submission_id="sA").one()  # as first saved, for every test
        g.score, g.normalized, g.approved, g.teacher_changed, g.model_score = 4, 4, False, None, None
        db.commit()
    before = app.dependency_overrides.get(current_user)
    yield ids
    if before is None:
        app.dependency_overrides.pop(current_user, None)
    else:  # other test modules set their own signed-in user at import
        app.dependency_overrides[current_user] = before


def _as(uid: int) -> TestClient:
    app.dependency_overrides[current_user] = lambda: SessionLocal().get(User, uid)
    return TestClient(app)


OTHER_TEACHERS_CLASS = [
    ("get", "/grades/assignment/wA", None),
    ("get", "/grades/review/wA", None),
    ("get", "/grades/usage/wA", None),
    ("post", "/grades/sA/approve", {"score": 5}),
    ("post", "/grades", {"coursework_id": "wA", "submission_id": "sA"}),
    ("post", "/grades/batch", {"coursework_id": "wA"}),
    ("get", "/grouping/wA", None),
    ("get", "/courses/cA/assignments", None),
    ("get", "/courses/cA/assignments/wA/answer-key", None),
    ("get", "/courses/cA/assignments/wA/submissions", None),
    ("post", "/courses/cA/assignments/wA/sync", None),
    # claiming the assignment is in a class Bob does teach doesn't help
    ("get", "/courses/cB/assignments/wA/submissions", None),
    ("post", "/courses/cB/assignments/wA/sync", None),
    ("post", "/publish", {"course_id": "cB", "coursework_id": "wA", "mode": "dry_run"}),
]


@pytest.mark.parametrize("method,path,body", OTHER_TEACHERS_CLASS)
def test_web_app_hides_other_teachers_classes(world, method, path, body):
    c = _as(world["bob@school.test"])
    r = getattr(c, method)(path, **({"json": body} if body is not None else {}))
    assert r.status_code == 404, (path, r.status_code, r.text)
    with SessionLocal() as db:  # and nothing changed
        g = db.query(Grade).filter_by(submission_id="sA").one()
        assert (g.score, g.approved) == (4, False)


def test_teacher_still_reaches_own_class(world):
    c = _as(world["alice@school.test"])
    rows = c.get("/grades/assignment/wA").json()
    assert [r["student"] for r in rows] == ["Asha"]
    assert c.get("/courses/cA/assignments/wA/answer-key").status_code == 200
    assert c.post("/grades/sA/approve", json={}).status_code == 200


def test_unknown_assignment_is_not_found(world):
    c = _as(world["alice@school.test"])
    assert c.get("/grades/assignment/nope").status_code == 404


def test_new_class_is_found_without_waiting(world, monkeypatch):
    alice = world["alice@school.test"]
    with SessionLocal() as db:
        user = db.get(User, alice)
        assert access.teaches(user, "cA")
        TEACHES["alice@school.test"] = {"cA", "cNew"}  # created in Classroom after the list was cached
        try:
            assert access.teaches(user, "cNew")
        finally:
            TEACHES["alice@school.test"] = {"cA"}


def test_expired_google_sign_in_asks_to_sign_in_again(world, monkeypatch):
    def expired(user):
        raise access.GoogleExpired()
    monkeypatch.setattr(access, "_fetch_course_ids", expired)
    c = _as(world["alice@school.test"])
    assert c.get("/grades/assignment/wA").status_code == 401


CONNECTOR_CALLS = [
    ("list_assignments", {"course_id": "cA"}),
    ("get_answer_key", {"coursework_id": "wA"}),
    ("fetch_submissions", {"course_id": "cB", "coursework_id": "wA"}),
    ("list_submissions", {"coursework_id": "wA"}),
    ("read_submission", {"submission_id": "sA"}),
    ("list_grades", {"coursework_id": "wA"}),
    ("get_grade", {"submission_id": "sA"}),
    ("approve_grade", {"submission_id": "sA", "score": 5}),
    ("grading_plan", {"coursework_id": "wA"}),
    ("send_grades_to_classroom", {"course_id": "cB", "coursework_id": "wA"}),
]


@pytest.mark.parametrize("tool,args", CONNECTOR_CALLS)
def test_connector_hides_other_teachers_classes(world, tool, args):
    token = mcp_server._user_id.set(world["bob@school.test"])
    try:
        with pytest.raises(ToolError, match="Not found"):
            getattr(mcp_server, tool)(**args)
    finally:
        mcp_server._user_id.reset(token)
    with SessionLocal() as db:
        g = db.query(Grade).filter_by(submission_id="sA").one()
        assert (g.score, g.approved) == (4, False)


def test_connector_reaches_own_class(world):
    token = mcp_server._user_id.set(world["alice@school.test"])
    try:
        out = mcp_server.list_grades(coursework_id="wA")
        assert out["graded"] == 1
        assert mcp_server.get_grade(submission_id="sA")["score"] == 4
    finally:
        mcp_server._user_id.reset(token)


def test_privacy_and_terms_are_public(monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "contact_email", "help@school.test")
    before = app.dependency_overrides.pop(current_user, None)  # signed out
    c = TestClient(app)
    try:
        _check_pages(c)
    finally:
        if before is not None:
            app.dependency_overrides[current_user] = before


def _check_pages(c):
    for path, words in [("/privacy", ["Limited Use", "drive", "help@school.test", "myaccount.google.com/permissions"]),
                        ("/terms", ["drafts", "help@school.test"])]:
        r = c.get(path)
        assert r.status_code == 200
        assert "{{" not in r.text
        for w in words:
            assert w.lower() in r.text.lower(), (path, w)
