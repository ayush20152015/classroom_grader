"""Publish via the Classroom API (only for coursework this app created)."""

from googleapiclient.errors import HttpError

from app.publisher.types import GradeToPublish, PublishResult
from app.submissions.classroom import ClassroomClient


def publish_api(client: ClassroomClient, course_id, coursework_id, grades: list[GradeToPublish], dry_run: bool):
    results = []
    for g in grades:
        if dry_run:
            results.append(PublishResult(g.submission_id, g.student, g.score, "would_write"))
            continue
        try:
            resp = client.set_draft_grade(course_id, coursework_id, g.submission_id, g.score)
            ok = abs(float(resp.get("draftGrade", -1)) - g.score) < 1e-6
            results.append(
                PublishResult(g.submission_id, g.student, g.score, "ok" if ok else "mismatch",
                              "" if ok else f"Classroom stored {resp.get('draftGrade')}")
            )
        except HttpError as e:
            results.append(PublishResult(g.submission_id, g.student, g.score, "failed", str(e)))
    return results
