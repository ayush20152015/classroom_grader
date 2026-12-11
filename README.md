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
| `claude_app` | Your Claude plan, no API key | Claude in the teacher's own Claude app does the grading (see below) |

All three get the same rules and rubric; the rubric checks run in code either way.

## Grade with Claude in the Claude app (no commands)

With `LLM_PROVIDER=claude_app` this app doesn't call a model itself. Claude, in the
teacher's Claude desktop app (or claude.ai), grades through a connector that this app
hosts at `/mcp/<secret>`.

For the teacher:
1. Sign in to this web app with Google and click **Connect Claude** (top right).
   Click **Create my link** and copy it.
2. In Claude: **Settings → Connectors → Add custom connector**. Name it
   `Classroom Grader`, paste the link and click **Add**.
3. Save the question and rubric on the assignment's **Answer key** tab.
4. In a Claude chat, say: `Grade the "<assignment>" assignment with Classroom Grader.`
   Claude fetches the work from Classroom, reads every page, grades against the rubric
   and saves each grade (with feedback) here. The **Grade** tab updates live.
5. Approve anything flagged, then **Publish**. Assignments created by this app get
   draft grades through the Classroom API. Assignments created in Classroom get them
   through the publisher helper (below), or by hand from the CSV.

The connector tools are: list classes and assignments, read the answer key, fetch and
read submissions, save, list and approve grades, and send grades to Classroom (a dry
run first, then live). Grades are always drafts; nothing is returned to students.

### The publisher helper (assignments created in Classroom)

Google lets only a signed-in browser grade assignments that were created in Classroom
itself, and a hosted server must never hold a teacher's Google sign-in. So those publish
jobs wait (`waiting_for_helper`) for the **Classroom Grader helper**, a small Playwright
worker on the teacher's own computer:

- Set up once on the **Connect Claude** page: **Set up on this computer** shows one
  command for Mac (Terminal) or Windows (PowerShell). It needs Python 3.10+, installs
  Playwright into `~/.classroom-grader-helper`, puts a **Classroom Grader helper**
  shortcut on the Desktop and starts the helper.
- On first start a Chrome window opens and the teacher signs in to their school Google
  account by hand (the helper never sees the password). The session stays in the
  helper's own Chrome profile on that computer.
- While its window is open, it asks the app for publish jobs every few seconds over
  HTTPS (with its own `cgh_…` key, separate from the connector link), types each
  approved grade into the gradebook as a draft, re-reads the cell, never presses Return,
  and reports back. The Publish tab shows the results.
- Code: `app/publisher/helper_api.py` (server), `app/publisher/helper_client.py` (the
  helper, served as `/helper/classroom-grader-helper.pyz` together with
  `browser_writer.py` / `browser_selectors.py`), `helper_install.sh` / `.ps1`.
- Google's gradebook page is undocumented: check the selectors in
  `app/publisher/browser_selectors.py` with a dry run before the first live run.

The link works like a password: it lets Claude act as that teacher in this app.
Creating a new link replaces the old one, and **Disconnect** revokes it. Only a hash
of it is stored.

| Service | Module | Job |
|---|---|---|
| I Student response | `app/submissions` | Fetch submissions + attachments from Classroom, prepare pages |
| II Answer key | `app/answer_key` | Upload rubric + reference files, validate the rubric |
| III Auth | `app/auth` | Google OAuth, encrypted token storage, email allow-list |
| IV Grading | `app/grading` | Rubric-bound LLM grading (Gemini or Claude), review queue, normalisation |
| V Grade publisher | `app/publisher` | Draft grades to Classroom: API or Playwright, CSV backup |

## High-level design (HLD)

### Architecture

```mermaid
flowchart LR
    T(["👩‍🏫 Teacher<br/>browser"])

    subgraph Render["Render: Docker web service (stateless, scalable)"]
        UI["Web app<br/>app/static (HTML/CSS/JS)"]
        API["FastAPI<br/>REST API"]
        subgraph SVC["Services"]
            S3["III Auth<br/>Google OAuth + allow-list"]
            S1["I Student response<br/>fetch + prepare pages"]
            S2["II Answer key<br/>rubric + reference files"]
            S4["IV Grading<br/>rubric-bound LLM"]
            S5["V Publisher<br/>draft grades / CSV"]
        end
        W["Worker pool<br/>app/workqueue"]
    end

    subgraph Supabase["Supabase (free tier)"]
        PG[("Postgres<br/>users · answer keys · submissions<br/>grades · jobs queue")]
        ST[("Storage bucket<br/>pages · diagrams · CSVs")]
    end

    subgraph Google["Google"]
        OA["OAuth 2.0"]
        CR["Classroom API"]
        DR["Drive API"]
        GM["Gemini / Gemma<br/>(free tier)"]
    end

    CL["Claude API<br/>(optional, paid)"]

    T --> UI --> API
    API --> S3 & S1 & S2 & S4 & S5
    S3 <--> OA
    S1 & S4 & S5 -- "enqueue jobs" --> PG
    W -- "claim: FOR UPDATE SKIP LOCKED" --> PG
    W --> CR & DR
    W --> GM
    W -.-> CL
    W & S2 --> ST
```

The web tier keeps no state of its own: sessions are signed cookies, work lives in
the Postgres `jobs` table, and files live in the storage bucket. Any number of web
servers and workers can run behind a load balancer.

### Grading flow

```mermaid
sequenceDiagram
    autonumber
    actor T as Teacher
    participant UI as Web app
    participant API as FastAPI
    participant Q as Jobs table (Postgres)
    participant W as Worker
    participant G as Classroom + Drive
    participant S as Storage
    participant L as LLM (Gemini → Gemma)

    T->>UI: Save answer key (rubric, marks, reference pages)
    UI->>API: POST /answer-key
    API->>API: validate rubric (marks add up, vague criteria warned)
    API->>S: store reference pages

    T->>UI: Fetch from Classroom
    UI->>API: POST /sync
    API->>Q: 1 "sync" job → 1 "sync_one" job per student
    loop each student (2 workers per server)
        W->>Q: claim job
        W->>G: download attachments (streamed)
        W->>W: fix rotation, shrink photos
        W->>S: store pages
        W->>Q: save submission, mark done
    end

    T->>UI: Grade new
    UI->>API: POST /grades/batch
    API->>Q: 1 "grade" job per ungraded submission
    loop each submission
        W->>L: rubric + reference + student pages
        alt quota left on this model
            L-->>W: marks per criterion + evidence (JSON)
            W->>W: enforce rubric, clamp marks, flag doubts
            W->>Q: save grade (auto-approve if clean)
        else daily quota used up
            W->>L: next free model (Flash → Gemma)
            Note over W,Q: all models out → jobs wait until the reset
        end
    end
    UI->>API: poll GET /jobs/{id}

    T->>UI: Review flagged grades, approve or override
    T->>UI: Publish (dry run, then live)
    W->>G: draft grades (API) or CSV for manual entry
```

### Components

| Layer | Component | Responsibility |
|---|---|---|
| Client | `app/static` | Single-page app (hash routing, no build step): classes → assignment → answer key / grading / publish |
| API | `app/main.py` + routers | REST endpoints, OAuth session, static files |
| Auth (III) | `app/auth` | OAuth with PKCE, Fernet-encrypted Google tokens, email allow-list |
| Submissions (I) | `app/submissions` | Classroom/Drive client, page preparation (EXIF rotation, resize, PDFs as-is) |
| Answer key (II) | `app/answer_key` | Rubric validation, reference diagrams |
| Grading (IV) | `app/grading` | Prompt, providers (Gemini with model rotation, Claude), rubric enforcement, review reasons, min–max normalisation |
| Publisher (V) | `app/publisher` | Classroom API draft grades, Playwright browser path, CSV export |
| Queue | `app/workqueue.py`, `app/jobs_registry.py` | Postgres job queue, worker threads, heartbeats, retries, deferral on quota |
| Storage | `app/storage.py` | Local disk or Supabase Storage behind one interface |
| Data | `app/models.py` | `users`, `answer_keys`, `submissions`, `grades`, `publish_jobs`, `jobs` |

### Data model

```mermaid
erDiagram
    USER ||--o{ JOB : starts
    USER ||--o{ PUBLISH_JOB : runs
    ANSWER_KEY ||--o{ GRADE : "graded against"
    SUBMISSION ||--o| GRADE : has
    JOB ||--o{ JOB : "group → children"

    USER {
        int id
        string email
        text encrypted_token
    }
    ANSWER_KEY {
        int id
        string coursework_id
        json rubric
        float total_marks
        float min_marks
        json diagram_paths
        json warnings
    }
    SUBMISSION {
        string id
        string coursework_id
        string student_name
        string status
        text text
        json file_paths
        json skipped_files
    }
    GRADE {
        int id
        string submission_id
        float score
        float normalized
        json breakdown
        bool needs_review
        bool approved
        string model
    }
    JOB {
        int id
        string kind
        string ref
        json payload
        string status
        int attempts
        datetime heartbeat_at
        datetime run_after
        int group_id
    }
    PUBLISH_JOB {
        int id
        string mode
        string method
        string status
        json results
        string csv_path
    }
```

### Key design decisions

| Decision | Why |
|---|---|
| LLM reads the pages directly, no OCR | Handwriting and diagrams survive; one less model to host |
| Rubric is binding, enforced in code | The model can't invent, drop or overpay criteria; anything it had to interpret is flagged |
| Diagrams judged on meaning | A correct diagram drawn differently still earns the marks |
| Clean grades auto-approved, doubtful ones queued for the teacher | The teacher only reviews what needs a human |
| Postgres as the job queue | No extra service (Redis/SQS) on the free tier; `SKIP LOCKED` lets many workers share it |
| One job per student | Big classes survive restarts; a re-run skips finished students |
| Pause on quota, rotate free models | Stays free; never marks a student failed because of a rate limit |
| Draft grades only, never "Return" | The teacher stays in control of what students see |

### Grading similar answers together (optional, `REPRESENTATIVE_GRADING`)

Off by default; nothing changes unless you set it. Plan and reasoning: `docs/grading-architecture-plan.md`.

| Setting | Default | What it does |
|---|---|---|
| `REPRESENTATIVE_GRADING` | `off` | `shadow`: group similar answers, still grade everyone in full, record what reusing marks *would* have given (to measure it). `on`: reuse a group's marks for a member only after a per-criterion check says every criterion is the same. |
| `EMBEDDING_MODEL` / `EMBEDDING_DIMS` | `gemini-embedding-2` / `768` | Gemini's multimodal embeddings (needs `GEMINI_API_KEY`). On Google's free tier Google may use the content to improve its products: check your school's rules before sending student work. |
| `CLUSTER_METHOD` / `CLUSTER_SIMILARITY` | `agglomerative` / `0.93` | How answers are grouped (`threshold` = connected components). Calibrate on approved grades: `GET /grouping/{coursework_id}/calibration`. |
| `VERIFY_CLAUDE_MODEL` / `VERIFY_GEMINI_MODEL` | `claude-haiku-5-5` / same as grading | The lighter model that checks each member against its group's graded answer. |
| `CLAUDE_APP_BATCH_SIZE` | `10` | In the Claude app, how many students Claude grades per chat before asking for a fresh one. |

How it works: after a fetch, each submission is embedded (one vector per page, cached by content hash, blank pages skipped, mean-pooled per submission). "Find similar answers" on the Grade tab groups them; each group's medoid (a real answer) is graded in full; every other member gets a verification call (rubric + the representative's marks and evidence + the member's pages). Any criterion that is "different" or "unsure", an unreadable attachment, or a representative waiting for review means the member is graded in full. Outliers are always graded in full. Every grade records how it was made (`grading_mode`, cluster, representative, verdicts, prompt version, tokens), and teacher changes feed the false-equivalence rate shown on the Grade tab. In the Claude app, the connector offers `grading_plan`, `get_grade` and `save_verified_reuse`, with the same checks enforced on the server.

### Assignments with several questions, and retrieving only the reference pages a question needs

On the Answer key tab, tick "This assignment has several questions", list them (label as students write it, e.g. `1`, `Q2`, `3(a)`; question; reference answer; optional reference files for that question) and pick each rubric row's question. Keys without questions work exactly as before.

- **Splitting answers by question** (`app/grading/segmentation.py`): typed answers are split at the labels ("Q1.", "2)", "Question 3:"). Pages are matched to questions by a cheap model call on small page images (`SEGMENT_METHOD=llm`, the default with an AI key), or by comparing page and question embeddings (`embedding`, used in Claude-app mode). A page the model is unsure about goes to every question it might belong to; a question with no page found, or a failed split, gets every page. If a question's chosen pages turn out to hold nothing, it is graded again with every page.
- **Reference retrieval** (`app/grading/references.py`): when the key is saved, its reference files are split into pages and each page is tagged with its question (files attached to one question are tagged by you). Grading question 2 then sends only question 2's reference pages. The choice depends on the question only, never the student, so the prompt cache still works. `REFERENCE_TOKEN_BUDGET` (default 0 = off) caps reference tokens per question, dropping the pages least similar to the question first (needs embeddings).
- **Retrieval by rubric criterion** (the RAG step, one question or several): each reference page is also tagged with the rubric criteria it is evidence for (a cheap model call, or embeddings in Claude-app mode). Grading sends the `RAG_TOP_K` best pages per criterion (default 3) instead of every page; pages that couldn't be told apart are kept, cover pages are dropped. Pages are ranked by similarity to the criterion (`RAG_QUERY=criterion`, the same for every student, so caching keeps working) or to the student's answer (`answer`, more precise but no caching). If the key isn't indexed yet, or tagging fails, every page is sent as before.
- **Grading** (`app/grading/per_question.py`): one call per question with its criteria, reference pages and the student's pages; the question grades are combined into one grade, checked against the whole rubric. Each grade shows which pages were used per question. Similar-answer groups and reuse work per question.
- **Claude app**: Claude grades one question at a time across students (`get_answer_key`, `read_submission`, `save_grade`, `grading_plan` and `save_verified_reuse` take `question_id`), so a chat holds one question's reference pages and students' pages for it.

| Setting | Default | |
|---|---|---|
| `SEGMENT_METHOD` | `auto` | `llm` with an AI key, else `embedding` |
| `SEGMENT_SIDE` | `768` | page size sent for matching pages to questions |
| `REFERENCE_TOKEN_BUDGET` | `0` | per-question cap on reference-page tokens |
| `REFERENCE_MAX_PAGES` | `40` | pages indexed per reference file |
| `RAG_TOP_K` | `3` | reference pages kept per rubric criterion (`0` = every page) |
| `RAG_QUERY` | `criterion` | rank pages by the criterion, or by the student's `answer` |

### Predicted grades (`PREDICTED_GRADING`, on by default; `app/grading/prediction.py`)

In the Claude app, Claude grades part of the class (`PREDICTION_BUDGET_PCT`, 35%) and everyone else gets a predicted grade. Claude starts with `grading_plan`, which says whom to grade next:

1. The server embeds every answer (the same Gemini embeddings as the similar-answers grouping; per question when there are several). Students whose work couldn't be embedded are always graded by Claude.
2. Claude first grades students covering different kinds of answer, then whichever predictions are most doubtful, a few at a time, until 35% are graded.
3. Everyone else gets, per criterion, the similarity-weighted average of the 3 most similar students Claude graded (similarities rescaled within the class).
4. In the student's favour: each predicted grade is rounded up by the largest under-prediction measured on the graded students (each predicted from the others), and up to the half mark, never above a criterion's full marks.
5. Predictions whose closest graded answers disagree, or with no close answer, wait for the teacher. The rest are approved like a clean grade. Predicted grades are labelled on the Grade tab; a grade the teacher changes is kept and counts as graded.

`PREDICTED_GRADING=off` makes Claude grade everyone. It is not used while `REPRESENTATIVE_GRADING=on`.

| Setting | Default | |
|---|---|---|
| `PREDICTED_GRADING` | `on` | `off` = Claude grades every student |
| `PREDICTION_BUDGET_PCT` | `35` | share of the class Claude grades |
| `PREDICTION_K` | `3` | graded students each prediction is averaged from |

### Non-functional requirements

- **Scalability:** stateless web tier; scale web on traffic and workers on queue length (`WORKER_THREADS=0` on web, `python -m app.worker` for workers). Grading throughput is capped by the LLM quota.
- **Reliability:** heartbeats every 30 s; a job without one for 10 min goes back in the queue (up to 3 attempts); per-file download failures don't sink a submission.
- **Security and privacy:** Google tokens encrypted at rest; allow-listed sign-in; private storage bucket; HTTPS-only cookies in production; text inside student files is never treated as instructions.
- **Cost:** Render free plan, Supabase free Postgres and Storage, Gemini free tier. Claude is optional.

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

## Going public (letting any teacher sign in)

Every request is checked against the classes Google Classroom lists for the
signed-in teacher (`app/access.py`), so teachers can't open each other's classes.
The app also serves `/privacy` and `/terms`. To open sign-in to everyone:

1. **Render:** set `CONTACT_EMAIL` (shown on the privacy and terms pages).
2. **Read `/privacy` and `/terms`** and make sure every promise in them is one you
   keep (for example, deleting an account within 30 days of an email request).
3. **AI provider:** the Gemini free tier lets Google use what you send to improve
   its products. Student work is sent to Gemini for embeddings (and grading in
   `gemini` mode), so switch to a paid Gemini key before
   other schools' data goes through it.
4. **Google Cloud Console → OAuth consent screen:** fill in app name, support
   email, logo, homepage (`https://<your-domain>/`), privacy policy
   (`/privacy`) and terms (`/terms`), and add the domain under authorized domains.
   Google needs a domain you can verify in Search Console; you can't verify
   `onrender.com`, so add a custom domain on Render first.
5. **Submit for verification**, with a short demo video showing sign-in, each
   permission in use and the consent screen. The Classroom scopes are *sensitive*
   (a review of a few weeks). `drive.readonly` is *restricted*: it also needs a
   yearly CASA security assessment. Dropping it avoids that, but Drive
   attachments then can't be downloaded.
6. **After approval:** set the publishing status to *In production* and clear
   `ALLOWED_EMAILS` on Render. Until then, add teachers as test users (up to
   100) and to `ALLOWED_EMAILS`.
7. **Limits:** all teachers share one Gemini/Claude key and the free storage
   (1 GB files, 500 MB database). Watch the Storage page and upgrade as needed.

## To do

- **Automatic grade entry with Playwright needs more work.** For assignments
  created in Classroom itself, the helper on the teacher's computer enters grades
  in the browser (see "The publisher helper" above). It still needs work and
  testing before teachers can rely on it; until then, use the CSV export or enter
  those grades by hand.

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
