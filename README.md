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

## Deploy for free: Hugging Face Spaces + Neon

1. **Database:** create a free project at neon.tech (region: Singapore) and copy its
   connection string (`postgresql://…?sslmode=require`).
2. **Google OAuth** (no billing needed): in a Google Cloud project, enable the
   Classroom API and Drive API, configure the OAuth consent screen (add yourself as
   a test user) and create an OAuth client of type *Web application*.
3. **Space:** at huggingface.co → New Space → SDK **Docker** → blank template.
   Its app URL is `https://<username>-<space-name>.hf.space`.
4. **Secrets:** run `python scripts/gen_secrets.py`, then in the Space's
   Settings → Variables and secrets add:

   | Name | Value |
   |---|---|
   | `GOOGLE_CLIENT_ID` | from step 2 |
   | `GOOGLE_CLIENT_SECRET` | from step 2 |
   | `GOOGLE_REDIRECT_URI` | `https://<username>-<space-name>.hf.space/auth/callback` |
   | `ANTHROPIC_API_KEY` | your Anthropic API key |
   | `DATABASE_URL` | Neon connection string, as copied |
   | `SESSION_SECRET` | from `gen_secrets.py` |
   | `TOKEN_ENCRYPTION_KEY` | from `gen_secrets.py` |
   | `ALLOWED_EMAILS` | your Google account(s), comma-separated; nobody else can sign in |

5. **OAuth redirect:** add the same `…/auth/callback` URL as an authorized redirect
   URI on the OAuth client.
6. **Push the code:**
   ```bash
   git remote add space https://huggingface.co/spaces/<username>/<space-name>
   git push space main
   ```
   Use a Hugging Face access token (write) as the password. The first build takes
   ~10 minutes.
7. Open `https://<username>-<space-name>.hf.space/auth/login` directly (not the
   huggingface.co page: Google sign-in can't run inside its frame).

Free-tier notes: the Space sleeps after 48 h without visits and wakes on the next
one; uploaded files and OCR crops live in `/tmp` and are lost on restart (grades
stay in Neon). Claude usage is billed to your Anthropic account.

`deploy/cloudrun.sh` is kept as a paid alternative (Google Cloud Run).

## Tests

```bash
pytest
```
