from contextlib import asynccontextmanager

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.answer_key.router import router as answer_key_router
from app.auth.router import router as auth_router
from app.claude_app.mcp_server import ConnectorGate, http_app, mcp as claude_connector
from app.claude_app.router import router as connector_router
from app.config import get_settings
from app.db import init_db
from app.jobs_api import router as jobs_router
from app.grading.grouping import router as grouping_router
from app.grading.router import router as grading_router
from app.publisher.helper_api import router as helper_router
from app.publisher.router import router as publisher_router
from app.submissions.router import router as submissions_router
from app.storage_admin import router as storage_router
from app.workqueue import start_workers


@asynccontextmanager
async def lifespan(_app):
    init_db()
    import app.jobs_registry  # noqa: F401  (registers job handlers)

    start_workers(get_settings().worker_threads)
    http_app(rebuild=True)  # the Claude connector's endpoint, with a fresh session manager
    async with claude_connector.session_manager.run():
        yield


app = FastAPI(title="Classroom Grader", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=get_settings().session_secret, https_only=get_settings().secure_cookies)

app.include_router(auth_router)         # Service III
app.include_router(submissions_router)  # Service I
app.include_router(answer_key_router)   # Service II
app.include_router(grading_router)      # Service IV
app.include_router(grouping_router)     # similar answers (representative grading)
app.include_router(publisher_router)    # Service V
app.include_router(jobs_router)         # background job progress
app.include_router(connector_router)    # Claude app connector setup
app.include_router(helper_router)       # publisher helper on the teacher's computer
app.include_router(storage_router)      # how full storage is; removing an assignment's data
app.mount("/mcp", ConnectorGate())      # the Claude app connector itself: /mcp/<secret>


@app.get("/health")
def health():
    return {"ok": True}


STATIC = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def _versioned_index() -> str:
    """index.html with ?v=<content hash> on the script and stylesheet, so browsers load
    the new ones right after a deploy instead of a cached copy."""
    import hashlib
    html = (STATIC / "index.html").read_text()
    for name in ("app.js", "styles.css"):
        v = hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:12]
        html = html.replace(f"/static/{name}\"", f"/static/{name}?v={v}\"")
    return html


INDEX_HTML = _versioned_index()


@app.get("/", include_in_schema=False)
def index():
    return HTMLResponse(INDEX_HTML, headers={"Cache-Control": "no-cache"})


# public pages Google's app verification looks for: privacy policy and terms
LEGAL = Path(__file__).parent / "legal"
EFFECTIVE = "11 December 2026"


def _legal_page(name: str, request: Request) -> HTMLResponse:
    from html import escape
    email = get_settings().contact_email.strip()
    contact = (f'<a href="mailto:{escape(email)}">{escape(email)}</a>' if email
               else "the person who runs this copy of the app")
    html = ((LEGAL / f"{name}.html").read_text()
            .replace("{{CONTACT}}", contact)
            .replace("{{SITE}}", escape(request.url.netloc))
            .replace("{{EFFECTIVE}}", EFFECTIVE))
    return HTMLResponse(html)


@app.get("/privacy", include_in_schema=False)
def privacy(request: Request):
    return _legal_page("privacy", request)


@app.get("/terms", include_in_schema=False)
def terms(request: Request):
    return _legal_page("terms", request)
