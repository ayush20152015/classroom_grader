import json
import tempfile
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.orm import Session

from app.answer_key.validator import validate
from app.auth.router import current_user
from app.db import get_db
from app.models import AnswerKey
from app.schemas import RubricItem
from app.storage import store
from app.submissions.files import prepare_image

router = APIRouter(tags=["answer-key"])
_rubric_adapter = TypeAdapter(list[RubricItem])


@router.post("/courses/{course_id}/assignments/{coursework_id}/answer-key", status_code=201)
async def upload_answer_key(
    course_id: str,
    coursework_id: str,
    rubric: str = Form(..., description='JSON list: [{"id","criterion","marks","breakdown?","is_diagram?"}]'),
    total_marks: float = Form(...),
    min_marks: float = Form(0),
    question: str = Form(""),
    reference_answer: str = Form(""),
    diagrams: list[UploadFile] = File(default=[], description="Reference diagrams / answer pages (images or PDF)"),
    db: Session = Depends(get_db),
    _user=Depends(current_user),
):
    try:
        items = _rubric_adapter.validate_python(json.loads(rubric))
    except (json.JSONDecodeError, ValidationError) as e:
        raise HTTPException(422, {"errors": [f"Invalid rubric JSON: {e}"]})

    errors, warnings = validate(items, total_marks)
    if min_marks >= total_marks:
        errors.append("min_marks must be below total_marks")
    if errors:
        raise HTTPException(422, {"errors": errors, "warnings": warnings})

    paths = []
    with tempfile.TemporaryDirectory() as tmp:
        for f in diagrams:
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
            paths.append(store().put(f"answer_keys/{coursework_id}/{p.name}", p.read_bytes()))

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
    )
    db.add(key)
    db.commit()
    return {"key_id": key.id, "warnings": warnings}


def latest_key(db: Session, coursework_id: str) -> AnswerKey | None:
    return (
        db.query(AnswerKey)
        .filter_by(coursework_id=coursework_id)
        .order_by(AnswerKey.id.desc())
        .first()
    )


@router.get("/courses/{course_id}/assignments/{coursework_id}/answer-key")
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
        "warnings": key.warnings,
    }
