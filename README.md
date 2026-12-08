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

Grades Google Classroom submissions against a teacher's rubric with an LLM that
reads the students' pages directly (typed, handwritten or photographed, including
diagrams), so there is no separate OCR step.

| `LLM_PROVIDER` | Cost | Data |
|---|---|---|
| `gemini` (default, `gemini-3.8-flash`) | Free tier: key from aistudio.google.com, no card | Google may use free-tier content to improve its products (and human reviewers may see it). Check your school's rules before grading real student work. |
| `claude` (`claude-opus-5-5`) | A few cents per submission | API data isn't used for training by default |

Both get the same prompt and output schema; the rubric checks run in code either way.

| Service | Module | Job |
|---|---|---|
| I Student response | `app/submissions` | Fetch submissions + attachments from Classroom, prepare pages |
| II Answer key | `app/answer_key` | Upload rubric + reference files, validate the rubric |
| III Auth | `app/auth` | Google OAuth, encrypted token storage, email allow-list |
| IV Grading | `app/grading` | Rubric-bound LLM grading (Gemini or Claude), review queue, normalisation |
| V Grade publisher | `app/publisher` | Draft grades to Classroom: API or Playwright, CSV backup |

## Google setup (free, no billing)

In a Google Cloud project: enable the **Classroom API** and **Drive API**,
configure the OAuth consent screen (add yourself as a test user), and create an
OAuth client of type *Web application*. Add an authorized redirect URI for every
address you'll open the app at, e.g. `http://localhost:8000/auth/callback` and
`https://classroom-grader.onrender.com/auth/callback`.

## Deploy for free: Render + free Postgres (Supabase or Neon)

1. **Database:** a free Postgres: Supabase (Connect → Connection string → **Session
   pooler**, with your password filled in) or Neon. Paste the string as-is.
2. **Secrets:** run `python scripts/gen_secrets.py` for `TOKEN_ENCRYPTION_KEY`.
3. **Render:** sign up at render.com (no card), then **New → Blueprint** and pick
   this GitHub repo. `render.yaml` creates a free web service and asks for
   `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GEMINI_API_KEY`,
   `ANTHROPIC_API_KEY` (leave empty unless using Claude), `DATABASE_URL`,
   `ALLOWED_EMAILS` and `TOKEN_ENCRYPTION_KEY`.
4. Add `https://<service>.onrender.com/auth/callback` to the OAuth client, then
   open `https://<service>.onrender.com/auth/login`.

Free-tier notes: the service sleeps after ~15 min idle and takes up to a minute to
wake. Downloaded submission files live in `/tmp` and disappear on restart; grades
stay in the database, so just sync again before grading if that happens. The Gemini
free tier has rate limits; a "rate limit" error means wait a minute and retry.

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
4. `POST .../sync` → `{job_id}`: fetches the submissions in the background; poll `GET /jobs/{job_id}`.
5. `POST /grades/batch` → `{job_id}`: grades every ungraded submission (or the
   `submission_ids` given) in the background. Clean grades are auto-approved.
6. `GET /grades/review/{coursework_id}` → `POST /grades/{id}/approve` (optionally with a new score).
7. Publishing: `POST /publish` with `mode: dry_run`, check `GET /publish/{job_id}`,
   then `mode: live`. Assignments created by this app use the Classroom API; others
   need the browser publisher on your own computer (`python scripts/classroom_login.py`
   once, and check the selectors in `app/publisher/browser_selectors.py`).

## Staying on the free tier

Each Gemini model has its own daily free quota (the main Flash model allows only
about 20 requests a day). With `GEMINI_MODELS=auto` the grader starts with
`GEMINI_MODEL`, and when that model's daily quota is used up it moves on to the
other Flash models and then the Gemma models your key can use, which usually
allow far more requests per day. When every model is used up, grading pauses and
carries on by itself after the daily reset (midnight Pacific). Each grade records
which model produced it. To pin the order yourself, set a comma-separated list,
e.g. `GEMINI_MODELS=gemini-3.8-flash,gemma-4-31b-it`. See your limits at
https://ai.dev/rate-limit.

## Stateless design and scaling

Nothing important lives in one server's memory or disk:

- **Jobs** (fetch one student, grade one student, publish) are rows in the `jobs`
  table. Workers claim them with `SELECT … FOR UPDATE SKIP LOCKED`, so any number of
  servers can share the queue. A job whose worker dies (no heartbeat for 10 min) is
  put back in the queue, up to 3 attempts. Fetching again skips students already done.
- **Files** (student pages, reference diagrams, CSVs) go to a private Supabase
  Storage bucket when `STORAGE_BACKEND=supabase`, so any server can read them.
- **Sign-in** is a signed cookie, valid on every server.

Each web server runs `WORKER_THREADS` workers (2 by default). To scale web and
workers separately, set `WORKER_THREADS=0` on the web service and run
`python -m app.worker 4` as a worker service. Put the web service behind any load
balancer (Render, Cloud Run and ECS do this for you) and scale it on CPU or
requests; scale workers on the number of queued jobs. Grading speed is capped by
the LLM's rate limit, so add workers only up to what your plan allows.

The browser publisher is the exception: it needs the one signed-in Chrome
profile, so run it on your own computer.

## Other hosts

- **Hugging Face Spaces:** the README header and Dockerfile already fit a Docker Space;
  set the same secrets in the Space settings.
- **Google Cloud Run (paid):** `PROJECT_ID=… ./deploy/cloudrun.sh`.

## Tests

```bash
pytest
```
