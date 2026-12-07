---
title: Classroom Grader
emoji: 📝
colorFrom: blue
colorTo: green
sdk: docker
app_port: 7860
pinned: false
---

# Classroom Grader

Grades Google Classroom submissions against a teacher's rubric with Claude.
Claude reads the students' pages directly (typed, handwritten or photographed,
including diagrams), so there is no separate OCR step.

| Service | Module | Job |
|---|---|---|
| I Student response | `app/submissions` | Fetch submissions + attachments from Classroom, prepare pages |
| II Answer key | `app/answer_key` | Upload rubric + reference files, validate the rubric |
| III Auth | `app/auth` | Google OAuth, encrypted token storage, email allow-list |
| IV Grading | `app/grading` | Rubric-bound grading with Claude, review queue, normalisation |
| V Grade publisher | `app/publisher` | Draft grades to Classroom: API or Playwright, CSV backup |

## Google setup (free, no billing)

In a Google Cloud project: enable the **Classroom API** and **Drive API**,
configure the OAuth consent screen (add yourself as a test user), and create an
OAuth client of type *Web application*. Add an authorized redirect URI for every
address you'll open the app at, e.g. `http://localhost:8000/auth/callback` and
`https://classroom-grader.onrender.com/auth/callback`.

## Deploy for free: Render + Neon

1. **Database:** create a free project at neon.tech (region: Singapore) and copy its
   connection string (`postgresql://…?sslmode=require`).
2. **Secrets:** run `python scripts/gen_secrets.py` for `TOKEN_ENCRYPTION_KEY`.
3. **Render:** sign up at render.com (no card), then **New → Blueprint** and pick
   this GitHub repo. `render.yaml` creates a free web service and asks for
   `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `ANTHROPIC_API_KEY`,
   `DATABASE_URL`, `ALLOWED_EMAILS` and `TOKEN_ENCRYPTION_KEY`.
4. Add `https://<service>.onrender.com/auth/callback` to the OAuth client, then
   open `https://<service>.onrender.com/auth/login`.

Free-tier notes: the service sleeps after ~15 min idle and takes up to a minute to
wake. Downloaded submission files live in `/tmp` and disappear on restart; grades
stay in Neon, so just sync again before grading if that happens. Claude usage is
billed to your Anthropic account (a few cents per submission).

Each push to `main` redeploys automatically.

## Run locally

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,browser]"
playwright install chrome          # only for the browser publisher
cp .env.example .env               # fill in values; gen_secrets.py for the two keys
./scripts/run_local.sh             # http://localhost:8000
./scripts/run_public.sh            # optional: temporary public https link (cloudflared)
```

The quick-tunnel address changes every run; add `<address>/auth/callback` to the
OAuth client before signing in through it.

## Flow (all endpoints are in `/docs`)

1. `GET /auth/login`: sign in as the class's teacher (must be in `ALLOWED_EMAILS`).
2. `GET /courses/871022945550/assignments`: pick an assignment.
3. `POST .../answer-key`: rubric JSON, total marks, reference images/PDFs.
   Marks that don't add up → 422; vague criteria → warnings.
4. `POST .../sync`: download the submissions.
5. `POST /grades/batch`: grade everything. Clean grades are auto-approved.
6. `GET /grades/review/{coursework_id}` → `POST /grades/{id}/approve` (optionally with a new score).
7. Publishing: `POST /publish` with `mode: dry_run`, check `GET /publish/{job_id}`,
   then `mode: live`. Assignments created by this app use the Classroom API; others
   need the browser publisher on your own computer (`python scripts/classroom_login.py`
   once, and check the selectors in `app/publisher/browser_selectors.py`).

## Other hosts

- **Hugging Face Spaces:** the README header and Dockerfile already fit a Docker Space;
  set the same secrets in the Space settings.
- **Google Cloud Run (paid):** `PROJECT_ID=… ./deploy/cloudrun.sh`.

## Tests

```bash
pytest
```
