"""Service I (part 1): read courses, coursework, submissions and attachments."""

from pathlib import Path

from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

CHUNK = 8 * 1024 * 1024


def _paged(request_fn, key: str, **kw) -> list[dict]:
    out, token = [], None
    while True:
        resp = request_fn(pageToken=token, **kw).execute()
        out += resp.get(key, [])
        token = resp.get("nextPageToken")
        if not token:
            return out


class ClassroomClient:
    def __init__(self, creds):
        self.classroom = build("classroom", "v1", credentials=creds, cache_discovery=False)
        self.drive = build("drive", "v3", credentials=creds, cache_discovery=False)

    def courses(self) -> list[dict]:
        return _paged(self.classroom.courses().list, "courses", teacherId="me")

    def coursework(self, course_id: str) -> list[dict]:
        return _paged(self.classroom.courses().courseWork().list, "courseWork", courseId=course_id)

    def get_coursework(self, course_id: str, coursework_id: str) -> dict:
        return (
            self.classroom.courses()
            .courseWork()
            .get(courseId=course_id, id=coursework_id)
            .execute()
        )

    def students(self, course_id: str) -> dict[str, str]:
        rows = _paged(self.classroom.courses().students().list, "students", courseId=course_id)
        return {r["userId"]: r["profile"]["name"]["fullName"] for r in rows}

    def submissions(self, course_id: str, coursework_id: str) -> list[dict]:
        return _paged(
            self.classroom.courses().courseWork().studentSubmissions().list,
            "studentSubmissions",
            courseId=course_id,
            courseWorkId=coursework_id,
        )

    def set_draft_grade(self, course_id, coursework_id, submission_id, grade: float) -> dict:
        """Only works for coursework created by this Google Cloud project."""
        return (
            self.classroom.courses()
            .courseWork()
            .studentSubmissions()
            .patch(
                courseId=course_id,
                courseWorkId=coursework_id,
                id=submission_id,
                updateMask="draftGrade",
                body={"draftGrade": grade},
            )
            .execute()
        )

    def download(self, file_id: str, dest_dir: Path) -> Path:
        """Stream a Drive file straight to disk (never whole in memory).

        A file already downloaded with the same size is reused, so re-syncing is cheap.
        """
        meta = self.drive.files().get(fileId=file_id, fields="name,mimeType,size").execute()
        dest_dir.mkdir(parents=True, exist_ok=True)
        if meta["mimeType"].startswith("application/vnd.google-apps"):
            # Google Docs/Slides etc. → export as PDF
            req = self.drive.files().export_media(fileId=file_id, mimeType="application/pdf")
            path = dest_dir / f"{file_id}.pdf"
            size = None
        else:
            req = self.drive.files().get_media(fileId=file_id)
            path = dest_dir / f"{file_id}_{Path(meta['name']).name}"
            size = int(meta["size"]) if meta.get("size") else None
        if path.exists() and size is not None and path.stat().st_size == size:
            return path
        tmp = path.with_suffix(path.suffix + ".part")
        with open(tmp, "wb") as fh:
            dl = MediaIoBaseDownload(fh, req, chunksize=CHUNK)
            done = False
            while not done:
                _, done = dl.next_chunk(num_retries=3)
        tmp.replace(path)
        return path


def map_status(sub: dict) -> str:
    """Classroom state → the statuses from the API design notes."""
    if sub.get("state") in ("TURNED_IN", "RETURNED"):
        return "late" if sub.get("late") else "turned_in"
    return "no_response"


def drive_file_ids(sub: dict) -> list[str]:
    atts = sub.get("assignmentSubmission", {}).get("attachments", [])
    return [a["driveFile"]["id"] for a in atts if "driveFile" in a]
