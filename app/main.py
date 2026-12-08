from contextlib import asynccontextmanager

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.answer_key.router import router as answer_key_router
from app.auth.router import router as auth_router
from app.config import get_settings
from app.db import init_db
from app.grading.router import router as grading_router
from app.publisher.router import router as publisher_router
from app.submissions.router import router as submissions_router


@asynccontextmanager
async def lifespan(_app):
    init_db()
    yield


app = FastAPI(title="Classroom Grader", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=get_settings().session_secret, https_only=get_settings().secure_cookies)

app.include_router(auth_router)         # Service III
app.include_router(submissions_router)  # Service I
app.include_router(answer_key_router)   # Service II
app.include_router(grading_router)      # Service IV
app.include_router(publisher_router)    # Service V


@app.get("/health")
def health():
    return {"ok": True}


STATIC = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")
