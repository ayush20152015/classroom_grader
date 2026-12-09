"""Groups of likely-similar answers within ONE assignment and answer-key version.

Similarity is used only to choose which answers to compare; it never decides a grade.
Every cluster's representative is a real submission (the medoid), every member must
also be close to that representative, and anything unusual goes to the outlier set to be
graded on its own.

Methods:
- "threshold": the baseline the design asks to compare against: connected groups of
  answers whose cosine similarity is at least the threshold.
- "agglomerative": average-linkage merging, stopped at the threshold (resists chaining).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AnswerKey, ClusterRun, Grade, Submission


@dataclass
class Clusters:
    clusters: list[dict] = field(default_factory=list)  # {"cluster_id", "medoid", "members": [{"submission_id", "similarity"}]}
    outliers: list[dict] = field(default_factory=list)  # {"submission_id", "reason"}


def similarity_matrix(vectors: list[list[float]]) -> np.ndarray:
    x = np.asarray(vectors, dtype=float)
    x = x / np.clip(np.linalg.norm(x, axis=1, keepdims=True), 1e-12, None)
    return np.clip(x @ x.T, -1.0, 1.0)


def threshold_groups(s: np.ndarray, t: float) -> list[list[int]]:
    """Connected components of the graph 'similarity >= t'."""
    n, seen, groups = len(s), set(), []
    for i in range(n):
        if i in seen:
            continue
        stack, comp = [i], []
        seen.add(i)
        while stack:
            a = stack.pop()
            comp.append(a)
            for b in np.nonzero(s[a] >= t)[0]:
                if int(b) not in seen:
                    seen.add(int(b))
                    stack.append(int(b))
        groups.append(sorted(comp))
    return groups


def agglomerative(s: np.ndarray, t: float) -> list[list[int]]:
    """Average linkage: repeatedly merge the two groups with the highest mean pairwise
    similarity, while that mean is at least t."""
    groups = [[i] for i in range(len(s))]
    while len(groups) > 1:
        best, pair = -2.0, None
        for a in range(len(groups)):
            for b in range(a + 1, len(groups)):
                m = float(s[np.ix_(groups[a], groups[b])].mean())
                if m > best:
                    best, pair = m, (a, b)
        if pair is None or best < t:
            break
        a, b = pair
        groups[a] = sorted(groups[a] + groups[b])
        del groups[b]
    return groups


def medoid(s: np.ndarray, members: list[int]) -> int:
    """The member with the smallest total distance (1 - similarity) to the others."""
    sub = 1.0 - s[np.ix_(members, members)]
    return members[int(np.argmin(sub.sum(axis=1)))]


def build(ids: list[str], vectors: list[list[float]], method: str, threshold: float, min_size: int) -> Clusters:
    out = Clusters()
    if not ids:
        return out
    s = similarity_matrix(vectors)
    groups = threshold_groups(s, threshold) if method == "threshold" else agglomerative(s, threshold)
    n = 0
    for g in sorted(groups, key=lambda g: (-len(g), ids[g[0]])):
        if len(g) < min_size:
            out.outliers += [{"submission_id": ids[i], "reason": "no similar answer"} for i in g]
            continue
        m = medoid(s, g)
        close = [i for i in g if i == m or s[m, i] >= threshold]
        far = [i for i in g if i not in close]
        out.outliers += [{"submission_id": ids[i], "reason": "not close enough to the representative"} for i in far]
        if len(close) < min_size:
            out.outliers += [{"submission_id": ids[i], "reason": "no similar answer"} for i in close]
            continue
        n += 1
        out.clusters.append({
            "cluster_id": f"c{n}",
            "medoid": ids[m],
            "members": [{"submission_id": ids[i], "similarity": round(float(s[m, i]), 4)}
                        for i in sorted(close, key=lambda i: -s[m, i])],
        })
    return out


def cluster_assignment(db: Session, coursework_id: str, key: AnswerKey, model: str, dims: int,
                       method: str | None = None, threshold: float | None = None,
                       question_id: str | None = None) -> ClusterRun:
    """Cluster an assignment's embedded submissions (or their answers to one question) and
    store the run."""
    from app.grading.embeddings import PREPROCESSING_VERSION, question_vectors_of, submission_vectors

    st = get_settings()
    method = method or st.cluster_method
    threshold = st.cluster_similarity if threshold is None else threshold
    why: dict[str, str] = {}
    if question_id:
        vectors, why = question_vectors_of(db, coursework_id, key, question_id, model, dims)
    else:
        vectors = submission_vectors(db, coursework_id, model, dims)
    subs = db.query(Submission).filter_by(coursework_id=coursework_id).order_by(Submission.id).all()

    ids, vecs, outliers = [], [], []
    for sub in subs:
        if sub.status == "no_response":
            continue  # nothing to grade: 0 without asking the model
        if sub.skipped_files:
            outliers.append({"submission_id": sub.id, "reason": "an attachment couldn't be read"})
        elif sub.id not in vectors:
            outliers.append({"submission_id": sub.id,
                             "reason": why.get(sub.id, "not embedded (empty, blank or not processed yet)")})
        else:
            ids.append(sub.id)
            vecs.append(vectors[sub.id])
    found = build(ids, vecs, method, threshold, st.cluster_min_size)
    run = ClusterRun(coursework_id=coursework_id, answer_key_id=key.id, embedding_model=model,
                     preprocessing_version=PREPROCESSING_VERSION, method=method, threshold=threshold,
                     question_id=question_id,
                     clusters=found.clusters, outliers=outliers + found.outliers)
    db.add(run)
    db.commit()
    return run


def latest_run(db: Session, coursework_id: str, key: AnswerKey | None, question_id: str | None = None) -> ClusterRun | None:
    """The newest run for this assignment (or one of its questions), only if it was made
    for the current answer key."""
    run = (db.query(ClusterRun).filter_by(coursework_id=coursework_id, question_id=question_id)
           .order_by(ClusterRun.id.desc()).first())
    if run is None or key is None or run.answer_key_id != key.id:
        return None
    return run


def cluster_of(run: ClusterRun | None, submission_id: str) -> dict | None:
    for c in (run.clusters if run else []):
        if any(m["submission_id"] == submission_id for m in c["members"]):
            return c
    return None


# ---------- evaluation against teacher-approved grades ----------

TOLERANCE = 1e-6


def evaluate(db: Session, run: ClusterRun, tolerance: float = TOLERANCE) -> dict:
    """How well 'similar' predicted 'same grade', using grades the teacher approved.

    - cluster purity: share of members whose approved total equals their representative's.
    - per-criterion agreement with the representative.
    - false-equivalence rate of reused grades: reused (verified_reuse) grades the teacher
      then changed, out of all reused grades the teacher has approved.
    - shadow: grades where reuse *would* have happened, and how often that would have been
      wrong compared with the final (teacher-approved) grade.
    """
    ids = [m["submission_id"] for c in run.clusters for m in c["members"]] + [o["submission_id"] for o in run.outliers]
    grades = {g.submission_id: g for g in db.query(Grade).filter(Grade.submission_id.in_(ids))}

    def awarded(g):
        return {c["criterion_id"]: float(c["awarded"]) for c in (g.breakdown or [])}

    per_cluster, same_total, compared, crit_same, crit_n = [], 0, 0, 0, 0
    for c in run.clusters:
        rep = grades.get(c["medoid"])
        row = {"cluster_id": c["cluster_id"], "size": len(c["members"]), "compared": 0, "same_total": 0}
        if rep is not None and rep.approved:
            for m in c["members"]:
                g = grades.get(m["submission_id"])
                if m["submission_id"] == c["medoid"] or g is None or not g.approved:
                    continue
                row["compared"] += 1
                if abs(g.score - rep.score) <= tolerance:
                    row["same_total"] += 1
                if not (g.teacher_changed or rep.teacher_changed):
                    a, b = awarded(g), awarded(rep)
                    for cid in b:
                        crit_n += 1
                        crit_same += int(abs(a.get(cid, -1) - b[cid]) <= tolerance)
        compared += row["compared"]
        same_total += row["same_total"]
        per_cluster.append(row)

    reused = [g for g in grades.values() if g.grading_mode == "verified_reuse" and g.approved]
    wrong = [g for g in reused if g.teacher_changed and g.model_score is not None and abs(g.score - g.model_score) > tolerance]
    shadow = [g for g in grades.values() if g.shadow and g.shadow.get("would_reuse")]
    shadow_wrong = [g for g in shadow if abs(float(g.shadow.get("proposed_score", -1)) - g.score) > tolerance]
    return {
        "clusters": len(run.clusters),
        "clustered_submissions": sum(len(c["members"]) for c in run.clusters),
        "outliers": len(run.outliers),
        "cluster_purity": round(same_total / compared, 3) if compared else None,
        "members_compared": compared,
        "criterion_agreement": round(crit_same / crit_n, 3) if crit_n else None,
        "reused_grades": len(reused),
        "false_equivalence_rate": round(len(wrong) / len(reused), 3) if reused else None,
        "shadow_would_reuse": len(shadow),
        "shadow_false_equivalence_rate": round(len(shadow_wrong) / len(shadow), 3) if shadow else None,
        "per_cluster": per_cluster,
    }


def calibrate(db: Session, coursework_id: str, model: str, dims: int,
              thresholds=(0.8, 0.85, 0.88, 0.9, 0.92, 0.94, 0.96, 0.98)) -> list[dict]:
    """For each threshold: of the pairs of approved answers at least that similar, how
    many got the same total from the teacher. Pick a threshold whose rate is high enough
    for your class; raw cosine similarity is not a probability."""
    from app.grading.embeddings import submission_vectors

    vectors = submission_vectors(db, coursework_id, model, dims)
    grades = {g.submission_id: g for g in db.query(Grade).filter(Grade.submission_id.in_(list(vectors)), Grade.approved.is_(True))}
    ids = [i for i in vectors if i in grades]
    if len(ids) < 2:
        return []
    s = similarity_matrix([vectors[i] for i in ids])
    out = []
    for t in thresholds:
        pairs = same = 0
        for a in range(len(ids)):
            for b in range(a + 1, len(ids)):
                if s[a, b] >= t:
                    pairs += 1
                    same += int(abs(grades[ids[a]].score - grades[ids[b]].score) <= TOLERANCE)
        out.append({"threshold": t, "pairs": pairs, "same_grade_rate": round(same / pairs, 3) if pairs else None})
    return out
