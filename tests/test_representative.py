"""Similar-answer grouping and representative grading: embeddings (fake embedder),
clustering, representative + verification (fake provider), usage, evaluation, the
web endpoints and the connector's guardrails. The real Gemini embedding API is not called."""

import io
import os
import tempfile

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/test.db")
os.environ.setdefault("WORKER_THREADS", "0")
os.environ.setdefault("STORAGE_DIR", tempfile.mkdtemp())

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402

from app.auth.router import current_user  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.grading import clustering, embeddings, representative  # noqa: E402
from app.grading.usage import Usage, summary  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (AnswerKey, AssignmentInfo, ClusterRun, Grade, Job, Submission, SubmissionEmbedding,  # noqa: E402
                        UsageEvent, User)
from app.schemas import CriterionResult, CriterionVerdict, ScoreResult, VerifyResult  # noqa: E402
from app.storage import store  # noqa: E402

init_db()

RUBRIC = [{"id": "law", "criterion": "States F = ma", "marks": 2},
          {"id": "calc", "criterion": "Computes a = 4 m/s^2 with units", "marks": 3}]

# "answer families": submissions whose text contains a marker get that direction
DIRS = {"right": [1, 0, 0, 0], "units": [0.97, 0.24, 0, 0], "wrong": [0, 0, 1, 0], "other": [0, 0, 0, 1]}


class FakeEmbedder:
    model, dims = "fake-embed", 4

    def __init__(self):
        self.calls = 0

    def embed(self, item):
        self.calls += 1
        if item.text is None:
            return [0.5, 0.5, 0.5, 0.5]
        for k, v in DIRS.items():
            if k in item.text:
                return list(v)
        return [0.1, 0.1, 0.1, 0.9]


def crit(cid, awarded, match="equivalent", evidence="..."):
    return CriterionResult(criterion_id=cid, awarded=awarded, source="rubric", match=match,
                           evidence=evidence, reason="r", needs_review=False)


class FakeProvider:
    """Grades by the student's text; verifies by comparing it with the representative's."""

    name = "fake-llm"

    def __init__(self):
        self.graded, self.verified = [], []
        self.last_usage = Usage()
        self.last_model = "fake-llm"

    def __call__(self, shared, student):
        text = " ".join(p.get("text", "") for p in student)
        self.graded.append(text)
        self.last_usage = Usage(1000, 200, 0, 0, 1, "fake-llm")
        calc = 3 if "right" in text else 2 if "units" in text else 0
        return ScoreResult(criteria=[crit("law", 2 if "wrong" not in text else 0), crit("calc", calc)])

    def verify(self, shared, student):
        text = " ".join(p.get("text", "") for p in student)
        rep = shared[-1]["text"]
        self.verified.append(text)
        self.last_usage = Usage(300, 50, 0, 0, 1, "fake-small")
        same_calc = ("right" in text) == ("3/3" in rep)
        return VerifyResult(criteria=[
            CriterionVerdict(criterion_id="law", verdict="same", note="F = ma"),
            CriterionVerdict(criterion_id="calc", verdict="same" if same_calc else "different", note="units"),
        ])


@pytest.fixture
def mode(monkeypatch):
    st = get_settings()

    def set_mode(m):
        monkeypatch.setattr(st, "representative_grading", m)
    monkeypatch.setattr(st, "embedding_model", "fake-embed")
    monkeypatch.setattr(st, "embedding_dims", 4)
    monkeypatch.setattr(st, "cluster_similarity", 0.9)
    return set_mode


def _setup(cw: str, answers: dict[str, str]):
    """An assignment with an answer key and text submissions; returns the key id."""
    with SessionLocal() as db:
        key = AnswerKey(course_id="c", coursework_id=cw, question="2 kg, 8 N: a?", reference_answer="4 m/s^2",
                        total_marks=5, rubric=RUBRIC)
        db.add(key)
        for sid, text in answers.items():
            db.merge(Submission(id=sid, course_id="c", coursework_id=cw, student_id=sid, student_name=f"Student {sid}",
                                status="no_response" if text is None else "turned_in", text=text or "",
                                file_paths=[], skipped_files=[]))
        db.commit()
        return key.id


def _embed_all(cw):
    emb = FakeEmbedder()
    with SessionLocal() as db:
        for s in db.query(Submission).filter_by(coursework_id=cw):
            embeddings.embed_submission(db, s, emb)
    return emb


# ---------- clustering ----------

def test_medoid_threshold_and_agglomerative():
    v = [[1, 0], [0.99, 0.14], [0.98, 0.2], [0, 1], [0.1, 0.99], [0.7, 0.7]]
    s = clustering.similarity_matrix(v)
    assert np.allclose(np.diag(s), 1)
    a = clustering.build([f"s{i}" for i in range(6)], v, "agglomerative", 0.95, 2)
    groups = sorted(sorted(m["submission_id"] for m in c["members"]) for c in a.clusters)
    assert groups == [["s0", "s1", "s2"], ["s3", "s4"]]
    assert {c["medoid"] for c in a.clusters} == {"s1", "s3"} or {c["medoid"] for c in a.clusters} == {"s1", "s4"}
    assert [o["submission_id"] for o in a.outliers] == ["s5"]
    # threshold (connected components) chains through the in-between answer, agglomerative doesn't
    t = clustering.build([f"s{i}" for i in range(6)], v, "threshold", 0.7, 2)
    a = clustering.build([f"s{i}" for i in range(6)], v, "agglomerative", 0.7, 2)
    assert len(t.clusters) == 1 and len(t.clusters[0]["members"]) == 6
    assert len(a.clusters) >= 2


def test_build_handles_tiny_inputs():
    assert clustering.build([], [], "agglomerative", 0.9, 2).clusters == []
    one = clustering.build(["a"], [[1, 0]], "agglomerative", 0.9, 2)
    assert one.clusters == [] and [o["submission_id"] for o in one.outliers] == ["a"]


# ---------- embeddings ----------

def _png(color, size=(200, 200)):
    buf = io.BytesIO()
    img = Image.new("RGB", size, "white")
    if color != "white":
        img.paste(color, (20, 20, 180, 180))
    img.save(buf, "PNG")
    return buf.getvalue()


def test_embeddings_cache_blank_pages_and_staleness(mode):
    _setup("e1", {"e1a": "right answer"})
    with SessionLocal() as db:
        s = db.get(Submission, "e1a")
        s.file_paths = [store().put("submissions/e1/e1a/p1.png", _png("white")),
                        store().put("submissions/e1/e1a/p2.png", _png("black"))]
        db.commit()
        emb = FakeEmbedder()
        whole = embeddings.embed_submission(db, s, emb)
        assert emb.calls == 2  # text + the non-blank page; the blank page isn't sent
        rows = db.query(SubmissionEmbedding).filter_by(submission_id="e1a").all()
        assert len(rows) == 4 and sum(1 for r in rows if r.info.get("blank")) == 1
        assert whole.page_number == -1 and abs(sum(x * x for x in whole.vector) - 1) < 1e-9
        embeddings.embed_submission(db, s, emb)
        assert emb.calls == 2  # cached
        s.text = "wrong answer"
        db.commit()
        embeddings.embed_submission(db, s, emb)
        assert emb.calls == 3  # only the changed text
        assert db.query(SubmissionEmbedding).filter_by(submission_id="e1a").count() == 4  # stale rows gone
        assert db.query(UsageEvent).filter_by(submission_id="e1a", kind="embed").count() == 2


# ---------- representative grading with verification ----------

ANSWERS = {"r1": "right a=4 m/s^2", "r2": "right a = 4 m/s^2.", "r3": "right, 4 m/s^2",
           "u1": "units missing 4", "w1": "wrong 16", "n1": None}


def _cluster(cw, key_id):
    with SessionLocal() as db:
        key = db.get(AnswerKey, key_id)
        return clustering.cluster_assignment(db, cw, key, "fake-embed", 4).id


def test_on_reuses_only_fully_verified_members(mode):
    mode("on")
    kid = _setup("g1", ANSWERS)
    _embed_all("g1")
    run_id = _cluster("g1", kid)
    with SessionLocal() as db:
        run = db.get(ClusterRun, run_id)
        key = db.get(AnswerKey, kid)
        big = next(c for c in run.clusters if len(c["members"]) == 4)  # r1 r2 r3 u1 (units is close)
        assert {m["submission_id"] for m in big["members"]} == {"r1", "r2", "r3", "u1"}
        assert "n1" not in str(run.outliers) and "w1" in str(run.outliers)
        p = FakeProvider()
        done = representative.grade_cluster(db, key, run, big, provider=p, mode="on")
        grades = {g.submission_id: g for g in db.query(Grade).filter(Grade.submission_id.in_(["r1", "r2", "r3", "u1"]))}
    rep_id = big["medoid"]
    assert grades[rep_id].grading_mode == "representative"
    reused = [s for s, g in grades.items() if g.grading_mode == "verified_reuse"]
    assert len(reused) == 2 and "u1" not in reused  # u1 differs on "calc": graded in full
    assert grades["u1"].grading_mode == "individual" and grades["u1"].score == 4
    assert all(grades[s].score == 5 and grades[s].representative_submission_id == rep_id for s in reused)
    assert all(v["verdict"] == "same" for s in reused for v in grades[s].verification)
    assert done == {"reused": 2, "individual": 1, "skipped": 0}
    assert len(p.graded) == 2 and len(p.verified) == 3  # rep + u1 graded; 3 members verified
    with SessionLocal() as db:
        u = summary(db, "g1")
        assert u["by_step"]["verify"]["input_tokens"] == 900 and u["grades_by_mode"]["verified_reuse"] == 2
        # idempotent: a retried job doesn't grade or verify again
        p2 = FakeProvider()
        assert representative.grade_cluster(db, key, db.get(ClusterRun, run_id), big, provider=p2, mode="on")["skipped"] == 3
        assert p2.graded == [] and p2.verified == []


def test_shadow_grades_everyone_and_records_what_reuse_would_do(mode):
    mode("shadow")
    kid = _setup("g2", {k.replace("1", "s1").replace("2", "s2").replace("3", "s3"): v for k, v in ANSWERS.items()})
    _embed_all("g2")
    run_id = _cluster("g2", kid)
    with SessionLocal() as db:
        run, key = db.get(ClusterRun, run_id), db.get(AnswerKey, kid)
        big = max(run.clusters, key=lambda c: len(c["members"]))
        p = FakeProvider()
        representative.grade_cluster(db, key, run, big, provider=p, mode="shadow")
        gs = db.query(Grade).filter(Grade.submission_id.in_([m["submission_id"] for m in big["members"]])).all()
    assert len(p.graded) == len(big["members"])  # everyone graded in full
    members = [g for g in gs if g.submission_id != big["medoid"]]
    assert all(g.grading_mode == "individual" and g.shadow is not None for g in members)
    assert sorted(g.shadow["would_reuse"] for g in members) == [False, True, True]
    with SessionLocal() as db:
        ev = clustering.evaluate(db, db.get(ClusterRun, run_id))
    assert ev["shadow_would_reuse"] == 2 and ev["shadow_false_equivalence_rate"] == 0
    assert ev["cluster_purity"] == pytest.approx(2 / 3, abs=0.001)


def test_verification_failure_or_flagged_representative_means_full_grading():
    rep = Grade(score=5, breakdown=[], needs_review=True, approved=False)
    sub = Submission(skipped_files=[])
    same = [{"criterion_id": "law", "verdict": "same"}, {"criterion_id": "calc", "verdict": "same"}]
    assert not representative.reuse_allowed(same, rep, sub)[0]
    rep.needs_review = False
    assert representative.reuse_allowed(same, rep, sub)[0]
    assert not representative.reuse_allowed(same, rep, Submission(skipped_files=["x.heic"]))[0]
    key = AnswerKey(rubric=RUBRIC)
    v = representative.verdicts_for(key, VerifyResult(criteria=[CriterionVerdict(criterion_id="law", verdict="same"),
                                                                CriterionVerdict(criterion_id="bogus", verdict="same")]))
    assert [x["verdict"] for x in v] == ["same", "unsure"]  # missing → unsure; invented ignored


def test_evaluate_counts_teacher_changes_as_false_equivalence(mode):
    mode("on")
    kid = _setup("g3", {"x1": "right a", "x2": "right b", "x3": "right c"})
    _embed_all("g3")
    run_id = _cluster("g3", kid)
    with SessionLocal() as db:
        run, key = db.get(ClusterRun, run_id), db.get(AnswerKey, kid)
        representative.grade_cluster(db, key, run, run.clusters[0], provider=FakeProvider(), mode="on")
    c = _client(_uid())
    with SessionLocal() as db:
        reused = [g.submission_id for g in db.query(Grade).filter_by(grading_mode="verified_reuse", cluster_run_id=run_id)]
    try:
        assert c.post(f"/grades/{reused[0]}/approve", json={"score": 3}).status_code == 200
        with SessionLocal() as db:
            ev = clustering.evaluate(db, db.get(ClusterRun, run_id))
        assert ev["reused_grades"] == 2 and ev["false_equivalence_rate"] == 0.5
    finally:
        app.dependency_overrides.pop(current_user, None)


def test_calibration_rates_by_threshold(mode):
    mode("on")
    _setup("g4", {"k1": "right a", "k2": "right b", "k3": "units c", "k4": "wrong"})
    _embed_all("g4")
    with SessionLocal() as db:
        for sid, score in (("k1", 5), ("k2", 5), ("k3", 4), ("k4", 0)):
            db.add(Grade(submission_id=sid, answer_key_id=1, score=score, max_marks=5, normalized=score / 5,
                         breakdown=[], approved=True))
        db.commit()
        rows = {r["threshold"]: r for r in clustering.calibrate(db, "g4", "fake-embed", 4)}
    assert rows[0.98]["pairs"] == 1 and rows[0.98]["same_grade_rate"] == 1.0
    assert rows[0.9]["pairs"] == 3 and rows[0.9]["same_grade_rate"] == pytest.approx(0.333, abs=0.001)


# ---------- jobs and endpoints ----------

def _client(uid):
    app.dependency_overrides[current_user] = lambda: SessionLocal().get(User, uid)
    return TestClient(app)


def _uid():
    with SessionLocal() as db:
        u = db.query(User).filter_by(email="group@example.com").one_or_none() or User(email="group@example.com", encrypted_token="")
        db.add(u)
        db.commit()
        return u.id


def test_flag_off_changes_nothing(mode):
    mode("off")
    c = _client(_uid())
    with SessionLocal() as db:  # an assignment the app knows (unknown ones answer 404)
        if db.get(AssignmentInfo, "g5") is None:
            db.add(AssignmentInfo(coursework_id="g5", course_id="c5", title="g5"))
            db.commit()
    try:
        assert c.post("/grouping/g5/embed").status_code == 409
        assert c.get("/grouping/g5").json()["run"] is None
        from app.grading.router import _serialize  # noqa: F401  (unchanged API)
    finally:
        app.dependency_overrides.pop(current_user, None)


def test_endpoints_and_batch_grading_use_clusters(mode, monkeypatch):
    mode("on")
    kid = _setup("g6", {"y1": "right a", "y2": "right b", "y3": "wrong", "y4": None})
    uid = _uid()
    c = _client(uid)
    try:
        r = c.post("/grouping/g6/embed")
        assert r.json() == {"queued": 3, "already_embedded": 0}
        with SessionLocal() as db:
            jobs = db.query(Job).filter_by(kind="embed", ref="g6").all()
            assert len(jobs) == 3
            for j in jobs:
                j.status = "done"  # done by hand below with the fake embedder
            db.commit()
        _embed_all("g6")
        r = c.post("/grouping/g6/cluster", json={"method": "threshold", "threshold": 0.95})
        assert r.status_code == 200, r.text
        v = c.get("/grouping/g6").json()
        assert v["embedded"] == 3 and v["submissions"] == 3
        assert [len(x["members"]) for x in v["run"]["clusters"]] == [2]
        assert [o["student"] for o in v["run"]["outliers"]] == ["Student y3"]
        assert c.post("/grouping/g6/cluster", json={"threshold": 3}).status_code == 422
        assert c.get("/grouping/g6/calibration").status_code == 200

        monkeypatch.setattr(get_settings(), "llm_provider", "gemini")
        r = c.post("/grades/batch", json={"coursework_id": "g6"})
        assert r.status_code in (200, 202), r.text
        with SessionLocal() as db:
            kinds = sorted(j.kind for j in db.query(Job).filter(Job.ref == "g6", Job.kind.in_(["grade", "grade_cluster"])))
            assert kinds == ["grade", "grade", "grade_cluster"]  # the cluster, the outlier, the no-response
            for j in db.query(Job).filter(Job.ref == "g6", Job.status == "queued"):
                j.status = "cancelled"
            db.commit()
    finally:
        app.dependency_overrides.pop(current_user, None)
        _ = kid


def test_mcp_save_verified_reuse_guardrails(mode, monkeypatch):
    """The connector tool directly (no HTTP): reuse is refused unless everything checks out."""
    from mcp.server.mcpserver.exceptions import ToolError

    from app.claude_app import mcp_server

    mode("on")
    kid = _setup("g7", {"z1": "right a", "z2": "right b", "z3": "wrong"})
    _embed_all("g7")
    run_id = _cluster("g7", kid)
    uid = _uid()
    token = mcp_server._user_id.set(uid)
    try:
        with SessionLocal() as db:
            run = db.get(ClusterRun, run_id)
        cl = run.clusters[0]
        rep_id = cl["medoid"]
        other = next(m["submission_id"] for m in cl["members"] if m["submission_id"] != rep_id)
        same = [CriterionVerdict(criterion_id="law", verdict="same"), CriterionVerdict(criterion_id="calc", verdict="same")]

        plan = mcp_server.grading_plan("g7")
        assert plan["groups"][0]["representative"]["submission_id"] == rep_id
        assert [o["submission_id"] for o in plan["grade_in_full"]] == ["z3"]

        with pytest.raises(ToolError, match="representative in full first"):
            mcp_server.save_verified_reuse(other, rep_id, same)
        full = [crit("law", 2), crit("calc", 3)]
        mcp_server.save_grade(rep_id, full, "Well done.")
        with pytest.raises(ToolError, match="isn't in that representative's group"):
            mcp_server.save_verified_reuse("z3", rep_id, same)
        with pytest.raises(ToolError, match="differences or uncertainty in: calc"):
            mcp_server.save_verified_reuse(other, rep_id, same[:1])
        with pytest.raises(ToolError, match="differences"):
            mcp_server.save_verified_reuse(other, rep_id, [same[0], CriterionVerdict(criterion_id="calc", verdict="unsure")])
        row = mcp_server.save_verified_reuse(other, rep_id, same)
        assert row["score"] == 5 and row["grading_mode"] == "verified_reuse"
        g = mcp_server.get_grade(other)
        assert g["grading_mode"] == "verified_reuse" and len(g["criteria"]) == 2

        mcp_server.read_submission("z3", detail="low")
        with SessionLocal() as db:
            assert db.query(UsageEvent).filter_by(submission_id="z3", kind="read_submission", estimated=True).count() == 1

        mode("off")
        from app.config import get_settings as _gs
        old, _gs().predicted_grading = _gs().predicted_grading, "off"
        try:
            with pytest.raises(ToolError, match="turned off"):
                mcp_server.grading_plan("g7")
        finally:
            _gs().predicted_grading = old
    finally:
        mcp_server._user_id.reset(token)


def test_job_handlers(mode, monkeypatch):
    from app import jobs_registry
    from app.grading.embeddings import EmbeddingRateLimited
    from app.workqueue import Defer

    mode("on")
    kid = _setup("g8", {"q1": "right a", "q2": "right b"})
    monkeypatch.setattr(embeddings, "get_embedder", lambda: FakeEmbedder())
    with SessionLocal() as db:
        jobs_registry.embed(db, Job(kind="embed", payload={"submission_id": "q1"}))
        jobs_registry.embed(db, Job(kind="embed", payload={"submission_id": "q2"}))
        assert len(embeddings.submission_vectors(db, "g8", "fake-embed", 4)) == 2

        class Limited(FakeEmbedder):
            def embed(self, item):
                raise EmbeddingRateLimited("slow down", 30)
        monkeypatch.setattr(embeddings, "get_embedder", lambda: Limited())
        db.get(Submission, "q1").text = "right changed"
        db.commit()
        with pytest.raises(Defer):
            jobs_registry.embed(db, Job(kind="embed", payload={"submission_id": "q1"}))
    db_run = _cluster("g8", kid)
    monkeypatch.setattr("app.grading.representative.get_provider", lambda: FakeProvider())
    with SessionLocal() as db:
        run = db.get(ClusterRun, db_run)
        assert len(run.clusters) == 1
        jobs_registry.grade_cluster(db, Job(kind="grade_cluster", payload={
            "coursework_id": "g8", "run_id": run.id, "cluster_id": run.clusters[0]["cluster_id"]}))
        modes = sorted(g.grading_mode for g in db.query(Grade).filter(Grade.submission_id.in_(["q1", "q2"])))
        assert modes == ["representative", "verified_reuse"]
        db.add(AnswerKey(course_id="c", coursework_id="g8", total_marks=5, rubric=RUBRIC))  # key changed
        db.commit()
        with pytest.raises(RuntimeError, match="answer key changed"):
            jobs_registry.grade_cluster(db, Job(kind="grade_cluster", payload={
                "coursework_id": "g8", "run_id": run.id, "cluster_id": run.clusters[0]["cluster_id"]}))
