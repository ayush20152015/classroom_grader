# Classroom Grader: repository audit and plan for representative grading

Response to *"Architecture proposal & implementation prompt for Claude"* (multimodal RAG +
similarity clustering + representative grading + verification). As the brief asks, this is
the audit and a minimal change plan. **No code has been changed yet.**

## 0. The finding that matters most

In production the app runs with `LLM_PROVIDER=claude_app`: **Claude in the teacher's Claude
desktop app is the grader**, through the MCP connector. There is no server-side LLM call in
that path. So the brief's "repeated context" looks different here:

- `read_submission` (`app/claude_app/mcp_server.py:261`) sends every page of a student's
  work as a JPEG of up to 1568 px (`_pages`, line 143; up to `MAX_PDF_PAGES = 15`). That is
  roughly **1,500 to 2,500 input tokens per page**.
- Claude grades the whole class **in one chat**, so every student's pages stay in that chat.
  A class of 51 with 4 pages each is about 300k to 500k tokens of images. That is more than
  one chat can hold, so long sessions get compacted or cut off, and later students are graded
  with less room to think.
- The answer key and reference files (`get_answer_key`, line 199) are sent once per chat.
  They are *not* repeated per student in this mode.

So in the mode actually in use, the biggest saving is **not** RAG over reference material. It
is keeping each student's pages out of the long-lived chat, and not re-reading near-identical
work in full. RAG mainly helps the API modes (`gemini`, `claude`), where the rubric and
reference files are sent with every student.

## 1. Repository audit (current end-to-end flow)

| Step | Where | What happens now |
|---|---|---|
| Upload / sync | `app/jobs_registry.py:26` `sync`, `:56` `sync_one` | Lists Classroom submissions and queues one `sync_one` job per student. Downloads Drive attachments. |
| Preprocessing | `app/submissions/files.py:33` `prepare_image`, `:54` `prepare` | EXIF rotation and shrink to 1568 px for images. PDFs are kept whole. No cropping, blank-page detection or segmentation. |
| Question mapping | none | One assignment = **one question** plus a list of rubric criteria (`AnswerKey.question`, `AnswerKey.rubric`, `app/models.py:20`). No per-question or per-region splitting. |
| Answer key | `app/answer_key/router.py`, `validator.py` | Question, reference answer, rubric (id, marks, breakdown, is_diagram) and reference files (`diagram_paths`). Versioned only by row (`latest_key`). |
| Job queue | `app/workqueue.py` | Postgres `jobs` table with `SKIP LOCKED`, heartbeats, retries and deferral on quota. |
| Model call (API modes) | `app/grading/grader.py:101` `grade`, `providers.py` | `build_parts` = shared (rubric + reference files) + student (typed text + every file). Claude: one `messages.parse` call with `cache_control` on the shared part (`providers.py:48`). Gemini: one `generate_content` call, **no caching**, with model fallback on quota. One retry if the rubric shape is wrong. |
| Model call (claude_app) | `app/claude_app/mcp_server.py` | Claude calls `get_answer_key`, `read_submission` and `save_grade` per student, in one chat. |
| Output contract | `app/schemas.py` (`CriterionResult`, `ScoreResult`) | Per criterion: awarded, source, match, evidence, reason, needs_review. |
| Enforcement | `grader.py:42` `enforce_rubric`, `:69` `review_reasons` | Ids are checked, marks clamped, totals computed in code, and flags for review raised (vague items, unreadable work, near a grade boundary). |
| Persistence | `Grade` (`app/models.py:48`) | score, breakdown, needs_review, approved, review_reasons, model, feedback. **No provenance** (prompt version, answer-key id is stored, rubric version is implicit). |
| UI / API | `app/grading/router.py`, `app/static/app.js` | Grade tab, review/approve, publish. |
| Database | Neon Postgres (`render.yaml:25`), SQLite in tests | Neon supports `pgvector`, but at this scale it isn't needed (see 3.2). |
| Files | `app/storage.py` | Supabase Storage in production. |
| Token / cost tracking | **none** | Neither provider records `usage`; claude_app has no estimate either. |
| Tests | `tests/` (65 tests) | Fake providers and fake Classroom; no grading-quality evaluation set. |

**Already in place that the brief asks for:** rubric enforcement and totals in code; untrusted
student content treated as data (prompt rules plus checks in code); human review flags and
teacher override; prompt caching of the shared part for Claude; idempotent sync
(`_already_synced`).

**Missing:** token/cost measurement, embeddings, clustering, medoids, verification, grade
provenance, a feature flag, a teacher-labelled evaluation set, and segmentation by question
or region.

## 2. Proposed architecture, mapped to this codebase

| Brief layer | Where it would live | Notes |
|---|---|---|
| Measurement | new `app/grading/usage.py`; `usage` JSON on `Grade` | API modes: record `resp.usage`. claude_app: estimate tokens of the images each tool call returns. |
| Multimodal ingestion | `app/submissions/files.py` | Add page-level metadata (page number, size, blank detection). Region segmentation is **deferred**: one question per assignment today. |
| Embeddings | new `app/grading/embeddings.py` with a small `Embedder` interface (Gemini implementation + a fake for tests) | Stores model, version, dimensions, preprocessing version and content hash with every vector. |
| Vector storage | new `submission_embeddings` table (vector stored as JSON/bytes) | At ≤ a few hundred submissions per assignment, cosine similarity in numpy is fast enough. pgvector only if this grows. |
| Clustering | new `app/grading/clustering.py` (numpy only) | Start with the brief's baseline: threshold nearest-neighbour grouping with a noise/outlier set. Medoid = the real submission with the lowest total distance. Only within one assignment and answer-key version. |
| RAG | `app/answer_key/` (chunk reference files per page or criterion) | Worth it only when reference files are large. Measure first. |
| Representative grading | API modes: `grader.py`. claude_app: a new `grading_plan` tool | Grade the medoid in full first. |
| Member verification | API modes: a cheaper verification call (smaller model, compact medoid evidence + member pages). claude_app: Claude checks each member against the medoid's evidence and saves with `grading_mode="verified_reuse"` | **Every member is still looked at.** Reuse only on a high-confidence "equivalent" verdict; otherwise grade in full. |
| Provenance | new nullable `Grade` columns: `grading_mode`, `cluster_id`, `representative_submission_id`, `verification` (JSON), `prompt_version` | The brief's output contract, added without breaking the existing schema. |
| Feature flag | `REPRESENTATIVE_GRADING=off \| shadow \| on` in `app/config.py` | `off` = today's path, unchanged. |

## 3. Plan, in small reviewable steps

Each step ships behind the flag, keeps today's behaviour by default, and comes with tests.

1. **Measure (no behaviour change).** Record tokens per grade for the API providers. Estimate
   image tokens served per `read_submission` and `get_answer_key` in claude_app. Add a
   per-assignment usage summary to the Grade tab. *Exit:* a reproducible baseline.
2. **Quick win for claude_app (independent of clustering).** Let Claude grade in batches
   across fresh chats (`list_submissions` already says what's left). Offer an optional
   lower-resolution page mode for clearly legible typed or printed pages. *Exit:* a class of
   50 or more completes without running out of chat context.
3. **Embeddings + clustering, shadow only.** Embed each submission's pages after sync (a new
   `embed` job kind, idempotent on content hash + model version). Cluster per assignment.
   Show "similar answers" groups and medoids read-only. **No grade is changed.** *Exit:*
   cluster purity and outlier handling checked by the teacher on real classes.
4. **Representative grading + verification, shadow.** Grade the medoid; verify members.
   Record what *would* have been reused next to the normal grade. *Exit:* agreement with
   teacher-approved grades and a false-equivalence rate below an agreed threshold.
5. **Controlled rollout.** Turn the flag on per assignment, with teacher override and
   instant fallback.
6. **RAG over reference files**, only if step 1 shows reference context is a large share.

**Status (2026-12-09):** steps 1–5 are implemented behind `REPRESENTATIVE_GRADING`
(default `off`) and covered by tests with a fake embedder and a fake LLM. Step 6 (RAG over
reference files) is built too, together with assignments of several questions: reference
pages are tagged by question and only a question's pages are sent when grading it (per
question, not per student, so prompt caching keeps working). Not yet done against real
services: Gemini embeddings on real student pages, and threshold calibration on real
classes. Roll out as `shadow` first.

Retrieval now also works per rubric criterion (the brief's section 5): reference pages are
tagged with the criteria they support and grading sends the top `RAG_TOP_K` pages per
criterion, ranked by the criterion (default, cache-friendly) or by the student's answer.

## 4. Evaluation plan

- **Ground truth:** grades the teacher approved or changed are already stored
  (`Grade.approved`, scores edited in the web app). Pick 3 to 5 past assignments covering
  correct, partial, wrong sign/unit, alternative method, diagram, poor scan and blank pages.
- **Metrics:** tokens per submission (input/output, by path), detailed-grading call rate,
  verification call rate, per-criterion agreement with the teacher, false-equivalence rate
  (reused grade differs materially from the teacher's), latency.
- **Comparisons:** today's path vs measurement-only vs clustering + verification, on the same
  submissions. No saving is claimed until it's measured.

## 5. Decisions needed before building beyond step 1

1. **Which path to optimise:** claude_app (what you use now) or the API modes. The savings
   and design differ.
2. **Embedding model and privacy.** A multimodal embedding model has to run somewhere. Render's
   free plan (512 MB) can't run an image model locally. The practical option is Google's
   Gemini embedding API. On Google's **free tier, Google may use the content to improve its
   products**. That means student work, so check the school's rules; the paid tier doesn't
   have that term.
3. **Is one question per assignment always true** for your classes? (Answered: no. Several
   questions are now supported, with answers split by question.) If students answer
   several questions on one sheet, clustering needs question segmentation first, which is a
   bigger step.

## 6. Guardrails kept throughout

Existing interfaces stay; the flag defaults to off. No new database, queue or vector store:
Postgres and numpy. Every retrieval and cluster is filtered by teacher, assignment and
answer-key version. Similarity is never treated as proof of correctness or of misconduct.
Every reused grade carries member-level verification evidence. Uncertain, novel or materially
different work is graded in full or sent to the teacher.
