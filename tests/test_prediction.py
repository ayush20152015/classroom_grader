"""Predicted grades and their replay on a class graded student by student. A synthetic class
mirrors the owner's real one: page images all look alike (similarity ~0.95), but the
answers differ in content and in marks."""

import os
import tempfile

os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/test.db")
os.environ.setdefault("WORKER_THREADS", "0")
os.environ.setdefault("STORAGE_DIR", tempfile.mkdtemp())

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import storage_admin  # noqa: E402
from app.auth.router import current_user  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.grading import prediction  # noqa: E402
from app.grading.embeddings import PREPROCESSING_VERSION  # noqa: E402
from app.grading.usage import Usage  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AnswerKey, ClusterRun, Grade, Job, Submission, SubmissionEmbedding, User  # noqa: E402
from app.schemas import FinalAnswer, TranscribedPage, Transcript  # noqa: E402
from app.storage import store  # noqa: E402
from tests.test_questions import _png  # noqa: E402

init_db()

CW = "pr-cw"
RUBRIC = [{"id": "pr-law", "criterion": "States F = ma", "marks": 5},
          {"id": "pr-calc", "criterion": "Computes a", "marks": 10},
          {"id": "pr-units", "criterion": "Units", "marks": 5}]
# kinds of answer: (share of class, final answer, marks per criterion)
KINDS = {
    "right": (0.45, "4 m/s^2", {"pr-law": 5, "pr-calc": 10, "pr-units": 3}),     # 18
    "perfect": (0.15, "4 m/s²", {"pr-law": 5, "pr-calc": 10, "pr-units": 5}),    # 20, same number
    "wrong": (0.25, "16 m/s^2", {"pr-law": 5, "pr-calc": 4, "pr-units": 5}),     # 14
    "weak": (0.15, "", {"pr-law": 2, "pr-calc": 5, "pr-units": 3}),              # 10
}
N = 60


def _class(db):
    rng = np.random.default_rng(7)
    st = get_settings()
    db.query(Grade).filter(Grade.submission_id.like("pr-%")).delete(synchronize_session=False)
    db.query(Submission).filter_by(coursework_id=CW).delete()
    db.query(SubmissionEmbedding).filter_by(coursework_id=CW).delete()
    db.query(ClusterRun).filter_by(coursework_id=CW).delete()
    key = AnswerKey(course_id="pr-c", coursework_id=CW, question="2 kg, 8 N: a?", total_marks=20, rubric=RUBRIC)
    db.add(key)
    db.flush()
    centres = {k: rng.normal(size=8) for k in KINDS}
    look = rng.normal(size=8)
    kinds, i = [], 0
    for kind, (share, final, marks) in KINDS.items():
        for _ in range(round(N * share)):
            sid = f"pr-s{i:02d}"
            sub = Submission(id=sid, course_id="pr-c", coursework_id=CW, student_id=sid, student_name=f"{kind} {i}",
                             status="turned_in", text=f"answer {kind}", file_paths=[])
            sub.transcript = {"hash": prediction.transcript_hash(sub), "pages": {}, "page_q": {},
                              "final": {prediction.WHOLE: final}}
            db.add(sub)
            db.flush()
            jitter = {c: max(0, m - int(rng.integers(0, 2))) if c == "pr-units" else m for c, m in marks.items()}
            db.add(Grade(submission_id=sid, answer_key_id=key.id, score=sum(jitter.values()), max_marks=20,
                         normalized=sum(jitter.values()), grading_mode="individual",
                         breakdown=[{"criterion_id": c, "awarded": a} for c, a in jitter.items()]))
            text_vec = centres[kind] + rng.normal(scale=0.25, size=8)
            image_vec = look + rng.normal(scale=0.2, size=8)  # every page looks alike
            db.add(SubmissionEmbedding(submission_id=sid, coursework_id=CW, page_number=prediction.TRANSCRIPT_PAGE,
                                       modality="text", content_hash="h", embedding_model=st.embedding_model,
                                       dims=st.embedding_dims, preprocessing_version=prediction.TRANSCRIPT_VERSION,
                                       source_type="transcript", info={"question_id": prediction.WHOLE},
                                       vector=[float(x) for x in text_vec / np.linalg.norm(text_vec)]))
            db.add(SubmissionEmbedding(submission_id=sid, coursework_id=CW, page_number=-1, modality="image",
                                       content_hash="h", embedding_model=st.embedding_model, dims=st.embedding_dims,
                                       preprocessing_version=PREPROCESSING_VERSION, source_type="student_answer",
                                       vector=[float(x) for x in image_vec / np.linalg.norm(image_vec)]))
            kinds.append((sid, kind, image_vec / np.linalg.norm(image_vec)))
            i += 1
    # the owner's grouping: one big group around a "right" answer, members scaled by similarity
    med = kinds[0]
    members = [{"submission_id": sid, "similarity": float(np.dot(v, med[2]))} for sid, _, v in kinds]
    db.add(ClusterRun(coursework_id=CW, answer_key_id=key.id, embedding_model=st.embedding_model,
                      preprocessing_version=PREPROCESSING_VERSION, method="agglomerative", threshold=0.9,
                      clusters=[{"cluster_id": "1", "medoid": med[0], "members": members}], outliers=[]))
    db.commit()
    return key


@pytest.fixture
def cls():
    db = SessionLocal()
    key = _class(db)
    yield db, key
    db.close()


def test_final_answers_compare_numbers_not_spelling():
    n = prediction.norm_final
    assert n("4 m/s^2") == n("a = 4 m/s²") == n("4.0 m s^-2") == ("4",)
    assert n("16 m/s^2") != n("4 m/s^2")
    assert n("The force doubles.") == n("the force  doubles") == "the force doubles"
    assert n("") is None and n("[illegible]") is None


def test_replay_beats_the_similarity_formula(cls):
    db, key = cls
    r = prediction.replay(db, CW, 25)
    q = r["questions"][0]
    formula, text, pages = q["methods"]["formula"], q["methods"]["text"]["25"], q["methods"]["pages"]["25"]
    assert q["students_with_grades"] == N and text["claude_graded"] == 15 and text["predicted"] == 45
    # the formula gives everyone ~17: off by several marks for the 10s, 14s and 20s
    assert formula["mean_error"] > 2.5 and formula["worst_error"] > 6
    # by content: close to the real grade, and better than comparing how the pages look
    assert text["mean_error"] < 1.0 and text["worst_error"] <= 2.5, text
    assert text["mean_error"] < pages["mean_error"]
    up = text["rounded_up"]
    assert up["margin"] > 0 and up["most_below_on_unseen"] <= 1 and up["most_extra_marks"] <= 2 * up["margin"] + 1e-9
    rows = {x["student"]: x for x in r["students"]}
    assert all(x["given"] <= 20 and x["given"] >= x["predicted"] for x in rows.values())
    assert sum(x["given_minus_real"] < 0 for x in rows.values()) == 0  # nobody gets less than their real grade
    assert sum(x["graded_by_claude"] for x in rows.values()) == 15
    # predictions go up as well as down from the typical answer (18)
    predicted = [x["predicted"] for x in rows.values() if not x["graded_by_claude"]]
    assert max(predicted) > 18.5 and min(predicted) < 15


def test_a_different_final_answer_is_never_copied_from(cls):
    db, key = cls
    ids = [s.id for s in db.query(Submission).filter_by(coursework_id=CW).order_by(Submission.id)]
    truth = prediction.true_marks(db, key, prediction.WHOLE, ids)
    vecs = prediction.transcript_vectors(db, CW, prediction.WHOLE)
    finals = {s.id: s.transcript["final"][prediction.WHOLE] for s in db.query(Submission).filter_by(coursework_id=CW)}
    p = prediction.Predictor(ids, [vecs[i] for i in ids], finals, RUBRIC)
    right = [i for i, s in enumerate(ids) if finals[s] == "4 m/s^2"]
    wrong = [i for i, s in enumerate(ids) if finals[s] == "16 m/s^2"]
    # only "right" answers graded so far: a "wrong" one has no graded student with its answer
    pred = p.predict(wrong[0], {i: truth[ids[i]] for i in right[:5]})
    assert any("final answer differs" in x for x in pred["reasons"])
    # once a "wrong" one is graded, it predicts from that one, not from the closer-looking right ones
    pred = p.predict(wrong[0], {i: truth[ids[i]] for i in right[:5] + wrong[1:2]})
    assert [j for j, _ in pred["neighbours"]] == [wrong[1]] and not pred["reasons"][:1] == ["final answer differs from every graded student's"]


def test_transcribe_and_embed(cls, monkeypatch):
    db, key = cls

    class T:
        last_model, calls = "fake-reader", 0
        last_usage = Usage(100, 20, 0, 0, 1, "fake-reader")

        def transcribe(self, shared, student):
            T.calls += 1
            assert "[page 1]" in student[0]["text"] and "bytes" in student[1]
            return Transcript(pages=[TranscribedPage(page=1, text="a = F/m = 8/2 = 4 m/s^2")],
                              final_answers=[FinalAnswer(question_id=prediction.WHOLE, answer="4 m/s^2")])

    class E:
        model, dims = get_settings().embedding_model, get_settings().embedding_dims

        def embed(self, item):
            return [1.0, 0, 0, 0] if "4 m/s^2" in item.text else [0, 1.0, 0, 0]

    path = store().put(f"submissions/{CW}/pr-t/p1.png", _png(1))
    sub = Submission(id="pr-t", course_id="pr-c", coursework_id=CW, student_id="t", student_name="T",
                     status="turned_in", file_paths=[path])
    db.add(sub)
    db.commit()
    t = prediction.transcribe_submission(db, key, sub, provider=T())
    assert t["final"] == {prediction.WHOLE: "4 m/s^2"} and t["pages"]["1"].startswith("a = F/m")
    prediction.transcribe_submission(db, key, sub, provider=T())  # cached
    assert T.calls == 1
    prediction.embed_transcript(db, key, sub, E())
    assert prediction.transcript_vectors(db, CW, prediction.WHOLE)["pr-t"] == [1.0, 0, 0, 0]
    # removing the student's files removes the transcript made from them
    storage_admin.remove_assignment(db, CW, "files")
    db.refresh(sub)
    assert sub.transcript is None and not prediction.has_transcript(sub)


def test_endpoints(cls):
    db, key = cls
    user = db.query(User).filter_by(email="pr@example.com").first() or User(email="pr@example.com", encrypted_token="")
    db.add(user)
    sub = db.get(Submission, "pr-s00")
    sub.transcript = None  # one student still needs a transcript
    db.commit()
    uid = user.id
    app.dependency_overrides[current_user] = lambda: SessionLocal().get(User, uid)
    try:
        c = TestClient(app)
        st = c.get(f"/prediction/{CW}").json()
        assert (st["submissions"], st["transcribed"], st["graded"]) == (N, N - 1, N)
        r = c.post(f"/prediction/{CW}/prepare").json()
        assert r["queued"] == 1
        jobs = SessionLocal().query(Job).filter_by(kind="transcribe", ref=CW).all()
        assert [j.payload["submission_id"] for j in jobs] == ["pr-s00"]
        assert c.post(f"/prediction/{CW}/prepare").json()["job_id"] == r["job_id"]  # not queued twice
        rep = c.get(f"/prediction/{CW}/replay?budget=20").json()
        assert rep["questions"][0]["methods"]["text"]["20"]["claude_graded"] == 12
        assert c.get(f"/prediction/{CW}/replay?budget=0").status_code == 422
    finally:
        app.dependency_overrides.pop(current_user, None)
        s = SessionLocal()
        s.query(Job).filter(Job.ref.in_([CW, f"predict:{CW}"])).delete(synchronize_session=False)
        s.commit()


def test_benefit_of_doubt_is_capped_at_full_marks():
    b = prediction.benefit_of_doubt([(18, 20, False), (19.5, 19, False), (5, 15, True)], 20)
    assert b["margin"] == 2 and b["of"] == 2  # the flagged one goes to the teacher
    assert b["most_extra_marks"] == 1  # 19.5 + 2 is capped at 20


def test_runs_without_reading_sheets(cls):
    db, key = cls
    db.query(SubmissionEmbedding).filter_by(coursework_id=CW, source_type="transcript").delete()
    db.commit()
    r = prediction.replay(db, CW, 25)
    q = r["questions"][0]
    assert q["methods"]["text"] is None and q["methods"]["pages"]["25"]["claude_graded"] == 15
    assert q["students_by"] == "pages" and len(r["students"]) == N
