from dataclasses import asdict, dataclass


@dataclass
class GradeToPublish:
    submission_id: str
    student: str
    score: float


@dataclass
class PublishResult:
    submission_id: str
    student: str
    score: float
    result: str  # ok | would_write | mismatch | failed | skipped
    detail: str = ""
    screenshot: str = ""

    def as_dict(self):
        return asdict(self)


class NeedsLogin(Exception):
    """The saved browser profile is no longer signed in to Google."""
