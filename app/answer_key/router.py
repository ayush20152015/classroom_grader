import json
import tempfile
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.orm import Session

from app.answer_key.validator import validate
from app.access import course_coursework_access
from app.auth.router import current_user
from app.db import get_db
from app.models import AnswerKey
from app.schemas import Question, RubricItem
from app.storage import store
from app.storage_admin import remember_size
from app.submissions.files import prepare_image

router = APIRouter(tags=["answer-key"])
_rubric_adapter = TypeAdapter(list[RubricItem])
_questions_adapter = TypeAdapter(list[Question])


@router.post("/courses/{course_id}/assignments/{coursework_id}/answer-key", status_code=201,
             dependencies=[Depends(course_coursework_access)])
async def upload_answer_key(
    course_id: str,
    coursework_id: str,
    rubric: str = Form(..., description='JSON list: [{"id","criterion","marks","breakdown?","is_diagram?"}]'),
    total_marks: float = Form(...),
    min_marks: float = Form(0),
    question: str = Form(""),
    reference_answer: str = Form(""),
    diagrams: list[UploadFile] = File(default=[], description="Reference diagrams / answer pages (images or PDF)"),
    questions: str = Form("", description='Several questions: JSON [{"id","label","text","reference_answer"}]; '
                                          "each rubric item then has a question_id"),
    question_files: list[UploadFile] = File(default=[], description="Reference files that belong to one question"),
    question_files_for: str = Form("", description="JSON list: the question id of each question_files entry"),
    db: Session = Depends(get_db),
    user=Depends(current_user),
):
    try:
        items = _rubric_adapter.validate_python(json.loads(rubric))
    except (json.JSONDecodeError, ValidationError) as e:
        raise HTTPException(422, {"errors": [f"Invalid rubric JSON: {e}"]})
    try:
        qs = _questions_adapter.validate_python(json.loads(questions)) if questions.strip() else []
        files_for = json.loads(question_files_for) if question_files_for.strip() else []
    except (json.JSONDecodeError, ValidationError) as e:
        raise HTTPException(422, {"errors": [f"Invalid questions JSON: {e}"]})
    if len(qs) == 1:  # one question is the ordinary case
        qs, items = [], [i.model_copy(update={"question_id": None}) for i in items]
    if len(files_for) != len(question_files) or any(f not in {q.id for q in qs} for f in files_for):
        raise HTTPException(422, {"errors": ["Each question file needs the id of one of the questions"]})

    errors, warnings = validate(items, total_marks, qs)
    if min_marks >= total_marks:
        errors.append("min_marks must be below total_marks")
    if errors:
        raise HTTPException(422, {"errors": errors, "warnings": warnings})

    paths, file_questions = [], {}
    with tempfile.TemporaryDirectory() as tmp:
        for f, for_q in [(f, None) for f in diagrams] + list(zip(question_files, files_for)):
            ctype = f.content_type or ""
            if not (ctype.startswith("image/") or ctype == "application/pdf"):
                raise HTTPException(422, {"errors": [f"{f.filename} is not an image or PDF"]})
            p = Path(tmp) / f"{uuid.uuid4().hex[:8]}_{Path(f.filename or 'file').name}"
            p.write_bytes(await f.read())
            if ctype.startswith("image/"):
                try:
                    p = prepare_image(p, Path(tmp) / "ready")
                except OSError:
                    raise HTTPException(422, {"errors": [f"{f.filename} could not be opened as an image"]})
            data = p.read_bytes()
            paths.append(store().put(f"answer_keys/{coursework_id}/{p.name}", data))
            remember_size(db, paths[-1], len(data))
            if for_q:
                file_questions[paths[-1]] = for_q

    key = AnswerKey(
        course_id=course_id,
        coursework_id=coursework_id,
        question=question,
        reference_answer=reference_answer,
        total_marks=total_marks,
        min_marks=min_marks,
        rubric=[i.model_dump() for i in items],
        diagram_paths=paths,
        warnings=warnings,
        questions=[q.model_dump() for q in qs] or None,
        file_questions=file_questions or None,
    )
    db.add(key)
    db.commit()
    from app.grading import references

    if references.wanted(key):  # reference pages tagged by question, for retrieval
        from app import workqueue
        from app.models import Job
        db.add(Job(kind="index_key", ref=str(key.id), label="answer key", user_id=getattr(user, "id", None),
                   payload={"key_id": key.id}))
        db.commit()
        workqueue.notify()
    return {"key_id": key.id, "warnings": warnings, "questions": len(qs) or 1}


def latest_key(db: Session, coursework_id: str) -> AnswerKey | None:
    return (
        db.query(AnswerKey)
        .filter_by(coursework_id=coursework_id)
        .order_by(AnswerKey.id.desc())
        .first()
    )


@router.get("/courses/{course_id}/assignments/{coursework_id}/answer-key",
            dependencies=[Depends(course_coursework_access)])
def get_answer_key(course_id: str, coursework_id: str, db: Session = Depends(get_db), _user=Depends(current_user)):
    key = latest_key(db, coursework_id)
    if key is None:
        raise HTTPException(404, "No answer key yet")
    return {
        "key_id": key.id,
        "question": key.question,
        "reference_answer": key.reference_answer,
        "total_marks": key.total_marks,
        "min_marks": key.min_marks,
        "rubric": key.rubric,
        "files": [Path(p).name for p in key.diagram_paths],
        "questions": key.questions or [],
        "file_questions": {Path(p).name: q for p, q in (key.file_questions or {}).items()},
        "warnings": key.warnings,
    }
