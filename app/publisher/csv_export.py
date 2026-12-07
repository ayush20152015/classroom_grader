import csv
from pathlib import Path

from app.publisher.types import GradeToPublish


def write_csv(grades: list[GradeToPublish], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["submission_id", "student", "score"])
        for g in grades:
            w.writerow([g.submission_id, g.student, f"{g.score:g}"])
    return path
