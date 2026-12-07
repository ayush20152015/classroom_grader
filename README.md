# Classroom Grader

Grades Google Classroom submissions against a teacher's rubric with Claude.

| Service | Module | Job |
|---|---|---|
| I Student response | `app/submissions` | Fetch submissions from Classroom, OCR text and crop diagrams |
| II Answer key | `app/answer_key` | Upload rubric + reference diagrams, validate the rubric |
| III Auth | `app/auth` | Google OAuth, encrypted token storage |
| IV Grading | `app/grading` | Rubric-bound grading with Claude, review queue, normalisation |
| V Grade publisher | `app/publisher` | Draft grades to Classroom: API or Playwright, CSV backup |

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,ocr,browser]"
playwright install chrome
cp .env.example .env      # fill in the values
ant auth login            # or set ANTHROPIC_API_KEY in .env
uvicorn app.main:app --reload
```

Google Cloud: create a project, enable the **Classroom API** and **Drive API**,
set up the OAuth consent screen (add yourself as a test user), and create an
OAuth client of type *Web application* with redirect URI
`http://localhost:8000/auth/callback`.

## Flow (all endpoints are in http://localhost:8000/docs)

1. `GET /auth/login` — sign in as the class's teacher.
2. `GET /courses/871022945550/assignments` — pick an assignment.
3. `POST .../answer-key` — rubric JSON, total marks, reference diagrams.
   Marks that don't add up → 422; vague criteria → warnings.
4. `POST .../sync` — download submissions and OCR them.
5. `POST /grades/batch` — grade everything. Clean grades are auto-approved.
6. `GET /grades/review/{coursework_id}` → `POST /grades/{id}/approve` (optionally with a new score).
7. `python scripts/classroom_login.py` once, for the browser publisher.
8. `POST /publish` with `mode: dry_run`, check `GET /publish/{job_id}`, then `mode: live`.

Before the first live browser run, check the selectors in
`app/publisher/browser_selectors.py` against the real Grades page (instructions in the file).

## Tests

```bash
pytest
```
