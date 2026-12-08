/* Classroom Grader web app: plain JS, no build step.
   Routes:  #/                      your classes
            #/c/{course}            assignments in a class
            #/c/{course}/a/{work}   one assignment: answer key, grading, publish */

const $ = (sel, root = document) => root.querySelector(sel);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (n) => (n == null ? "–" : Number(n).toLocaleString(undefined, { maximumFractionDigits: 2 }));

class HttpError extends Error {
  constructor(status, detail) {
    super(typeof detail === "string" ? detail : detail?.errors?.join("; ") || JSON.stringify(detail));
    this.status = status; this.detail = detail;
  }
}

async function api(path, opts = {}) {
  const init = { credentials: "same-origin", ...opts };
  if (opts.json !== undefined) {
    init.method = init.method || "POST";
    init.headers = { "Content-Type": "application/json" };
    init.body = JSON.stringify(opts.json);
  }
  const res = await fetch(path, init);
  const body = res.headers.get("content-type")?.includes("json") ? await res.json() : await res.text();
  if (res.status === 401) { showLogin(); throw new HttpError(401, "Signed out"); }
  if (!res.ok) throw new HttpError(res.status, body?.detail ?? body);
  return body;
}

function toast(msg, bad = false) {
  const t = $("#toast");
  t.textContent = msg; t.className = "toast" + (bad ? " bad" : ""); t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => (t.hidden = true), bad ? 7000 : 3500);
}

function crumbs(parts) {
  $("#crumbs").innerHTML = parts
    .map((p, i) => (p.href && i < parts.length - 1 ? `<a href="${p.href}">${esc(p.label)}</a>` : esc(p.label)))
    .join('<span class="sep">›</span>');
}

async function busy(btn, label, fn) {
  const old = btn.innerHTML; btn.disabled = true; btn.innerHTML = `<span class="spinner"></span> ${esc(label)}`;
  try { return await fn(); } finally { btn.disabled = false; btn.innerHTML = old; }
}

const cache = { courses: null, assignments: {} };
async function courses() { return (cache.courses ??= await api("/courses")); }
async function assignments(courseId) { return (cache.assignments[courseId] ??= await api(`/courses/${courseId}/assignments`)); }

/* ---------- auth ---------- */
function showLogin() {
  $("#account").innerHTML = ""; crumbs([]);
  $("#view").innerHTML = `
    <div class="card login">
      <h1>Classroom Grader</h1>
      <p class="muted">Grade Google Classroom submissions against your rubric.</p>
      <p><a class="btn primary" href="/auth/login">Sign in with Google</a></p>
      <p class="small muted">Only accounts on the app's allow-list can sign in.</p>
    </div>`;
}

async function loadAccount() {
  const me = await api("/auth/me");
  $("#account").innerHTML = `<span class="email">${esc(me.email)}</span><button class="btn small" id="logout">Sign out</button>`;
  $("#logout").onclick = async () => { await api("/auth/logout", { method: "POST" }); cache.courses = null; cache.assignments = {}; showLogin(); };
}

/* ---------- pages ---------- */
async function pageCourses() {
  crumbs([{ label: "Classes" }]);
  const list = await courses();
  $("#view").innerHTML = `
    <div class="page-head"><div><h1>Your classes</h1><p class="muted">Classes where you're a teacher.</p></div></div>
    ${list.length ? `<div class="grid">${list.map((c) => `
      <a class="card tile" href="#/c/${esc(c.id)}"><div class="title">${esc(c.name)}</div><div class="small muted">ID ${esc(c.id)}</div></a>`).join("")}</div>`
      : `<div class="card muted">No classes found where this account is a teacher.</div>`}`;
}

async function pageAssignments(courseId) {
  const course = (await courses()).find((c) => c.id === courseId);
  crumbs([{ label: "Classes", href: "#/" }, { label: course?.name ?? courseId }]);
  const list = await assignments(courseId);
  $("#view").innerHTML = `
    <div class="page-head"><div><h1>${esc(course?.name ?? "Class")}</h1><p class="muted">${list.length} assignment${list.length === 1 ? "" : "s"}</p></div></div>
    <div class="card">${list.length ? `
      <table><thead><tr><th>Assignment</th><th>Max points</th><th class="hide-sm">Grades go back via</th></tr></thead><tbody>
      ${list.map((a) => `<tr class="clickable" data-href="#/c/${esc(courseId)}/a/${esc(a.id)}">
        <td>${esc(a.title)}</td><td>${fmt(a.max_points)}</td>
        <td class="hide-sm">${a.app_created ? '<span class="pill ok">Classroom API</span>' : '<span class="pill info">CSV / browser</span>'}</td></tr>`).join("")}
      </tbody></table>` : '<p class="muted">No assignments in this class yet.</p>'}</div>`;
  document.querySelectorAll("tr[data-href]").forEach((tr) => (tr.onclick = () => (location.hash = tr.dataset.href)));
}

async function pageAssignment(courseId, workId, tab = "key") {
  const course = (await courses()).find((c) => c.id === courseId);
  const work = (await assignments(courseId)).find((a) => a.id === workId);
  crumbs([{ label: "Classes", href: "#/" }, { label: course?.name ?? courseId, href: `#/c/${courseId}` }, { label: work?.title ?? workId }]);
  $("#view").innerHTML = `
    <div class="page-head"><div><h1>${esc(work?.title ?? "Assignment")}</h1>
      <p class="muted">${work?.max_points ? `Out of ${fmt(work.max_points)} points · ` : ""}${work?.app_created ? "Created by this app" : "Created in Classroom"}</p></div></div>
    <div class="tabs">
      <button data-tab="key">1. Answer key</button>
      <button data-tab="grade">2. Submissions &amp; grades</button>
      <button data-tab="publish">3. Publish</button>
    </div>
    <div id="tab"></div>`;
  const show = async (name) => {
    document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
    history.replaceState(null, "", `#/c/${courseId}/a/${workId}/${name}`);
    $("#tab").innerHTML = '<p class="muted"><span class="spinner"></span> Loading…</p>';
    const ctx = { courseId, workId, work, show };
    try {
      if (name === "key") await tabKey(ctx);
      else if (name === "grade") await tabGrade(ctx);
      else await tabPublish(ctx);
    } catch (e) { if (e.status !== 401) $("#tab").innerHTML = `<div class="notice bad">${esc(e.message)}</div>`; }
  };
  document.querySelectorAll(".tabs button").forEach((b) => (b.onclick = () => show(b.dataset.tab)));
  await show(tab);
}

/* ---------- tab 1: answer key ---------- */
async function tabKey({ courseId, workId, work, show }) {
  let key = null;
  try { key = await api(`/courses/${courseId}/assignments/${workId}/answer-key`); } catch (e) { if (e.status !== 404) throw e; }
  const rows = key?.rubric?.length ? key.rubric : [{ id: "c1", criterion: "", marks: "" }];
  $("#tab").innerHTML = `
    ${key ? `<div class="notice ok">An answer key is saved${key.files.length ? ` with ${key.files.length} reference file(s)` : ""}. Saving again replaces it (reference files must be attached again).</div>` : ""}
    ${key?.warnings?.length ? `<div class="notice warn">The model will interpret these vague criteria (grades using them are flagged for your review):<ul>${key.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul></div>` : ""}
    <div id="key-errors"></div>
    <form id="key-form" class="card">
      <div class="field"><label>Question</label><textarea name="question" placeholder="What did you ask the students?">${esc(key?.question)}</textarea></div>
      <div class="field"><label>Reference answer (optional)</label><textarea name="reference_answer" placeholder="A model answer helps the grader understand your rubric.">${esc(key?.reference_answer)}</textarea></div>
      <h2>Rubric</h2>
      <table class="rubric"><thead><tr><th>Criterion (what earns the marks)</th><th>Marks</th><th class="hide-sm">Diagram?</th><th></th></tr></thead>
        <tbody id="rubric-rows"></tbody></table>
      <div class="btn-row" style="margin:.6rem 0 1rem"><button type="button" class="btn small" id="add-row">+ Add criterion</button>
        <span class="small muted">Rubric total: <b id="rubric-sum">0</b></span></div>
      <div class="row">
        <div class="field"><label>Total marks</label><input type="number" step="any" min="0" name="total_marks" value="${esc(key?.total_marks ?? work?.max_points ?? "")}" required></div>
        <div class="field"><label>Minimum marks (for normalising, usually 0)</label><input type="number" step="any" min="0" name="min_marks" value="${esc(key?.min_marks ?? 0)}"></div>
      </div>
      <div class="field"><label>Reference diagrams / answer pages (images or PDF, optional)</label><input type="file" name="diagrams" multiple accept="image/*,application/pdf"></div>
      <div class="btn-row"><button class="btn primary" type="submit">Save answer key</button></div>
    </form>`;

  const tbody = $("#rubric-rows");
  const addRow = (r = {}) => {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td><input type="text" class="crit" placeholder="e.g. States Newton's second law with the formula F = ma" value="${esc(r.criterion)}"></td>
      <td><input type="number" step="any" min="0" class="num marks" value="${esc(r.marks)}"></td>
      <td class="hide-sm"><input type="checkbox" class="diag" ${r.is_diagram ? "checked" : ""}></td>
      <td><button type="button" class="btn small danger" title="Remove">✕</button></td>`;
    tr.querySelector("button").onclick = () => { tr.remove(); sum(); };
    tr.querySelector(".marks").oninput = sum;
    tbody.appendChild(tr);
  };
  const sum = () => { $("#rubric-sum").textContent = fmt([...tbody.querySelectorAll(".marks")].reduce((a, i) => a + (parseFloat(i.value) || 0), 0)); };
  rows.forEach(addRow); sum();
  $("#add-row").onclick = () => addRow();

  $("#key-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const form = ev.target;
    const rubric = [...tbody.querySelectorAll("tr")]
      .map((tr, i) => ({ id: `c${i + 1}`, criterion: tr.querySelector(".crit").value.trim(), marks: parseFloat(tr.querySelector(".marks").value), is_diagram: tr.querySelector(".diag").checked }))
      .filter((r) => r.criterion || r.marks);
    if (rubric.some((r) => !(r.marks > 0) || !r.criterion)) { toast("Each criterion needs a description and marks above 0", true); return; }
    const fd = new FormData();
    fd.append("rubric", JSON.stringify(rubric));
    ["question", "reference_answer", "total_marks", "min_marks"].forEach((n) => fd.append(n, form.elements[n].value));
    [...form.elements.diagrams.files].forEach((f) => fd.append("diagrams", f));
    await busy(form.querySelector("[type=submit]"), "Saving…", async () => {
      try {
        const res = await api(`/courses/${courseId}/assignments/${workId}/answer-key`, { method: "POST", body: fd });
        toast(res.warnings.length ? "Saved, with warnings about vague criteria" : "Answer key saved");
        await show("key");
      } catch (e) {
        if (e.status === 422 && e.detail?.errors) {
          $("#key-errors").innerHTML = `<div class="notice bad">Please fix:<ul>${e.detail.errors.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></div>`;
          window.scrollTo({ top: 0, behavior: "smooth" });
        } else toast(e.message, true);
      }
    });
  };
}

/* ---------- tab 2: submissions & grades ---------- */
const STATUS = { turned_in: '<span class="pill ok">Turned in</span>', late: '<span class="pill warn">Late</span>', no_response: '<span class="pill bad">No response</span>' };

function gradeCell(r) {
  if (r.score == null) return '<span class="muted">Not graded</span>';
  const flag = r.approved ? '<span class="pill ok">Approved</span>' : '<span class="pill warn">Needs review</span>';
  return `<b>${fmt(r.score)}</b> / ${fmt(r.max)} ${flag}`;
}

function detailHtml(r) {
  if (r.score == null) return '<p class="muted">Not graded yet.</p>';
  return `<div class="detail">
    ${r.review_reasons?.length ? `<div class="notice warn">Why it needs review:<ul>${r.review_reasons.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></div>` : ""}
    ${r.breakdown.map((c) => `<div class="crit">
      <div><b>${esc(c.criterion_id)}</b> · ${fmt(c.awarded)} marks
        <span class="pill ${c.match === "equivalent" ? "ok" : c.match === "partial" ? "warn" : "bad"}">${esc(c.match.replace("_", " "))}</span>
        ${c.source === "interpreted" ? '<span class="pill info">interpreted</span>' : ""}</div>
      <div>${esc(c.reason)}</div>
      ${c.evidence ? `<div class="evidence small">“${esc(c.evidence)}”</div>` : ""}</div>`).join("")}
    <div class="btn-row" style="margin-top:.75rem">
      <label style="margin:0">Score</label>
      <input type="number" step="any" min="0" max="${esc(r.max)}" value="${esc(r.score)}" class="override" style="width:100px">
      <button class="btn small primary approve">${r.approved ? "Update score" : "Approve"}</button>
    </div></div>`;
}

async function tabGrade({ courseId, workId, show }) {
  let key = null;
  try { key = await api(`/courses/${courseId}/assignments/${workId}/answer-key`); } catch (e) { if (e.status !== 404) throw e; }
  const rows = await api(`/grades/assignment/${workId}`);
  const graded = rows.filter((r) => r.score != null);
  const review = graded.filter((r) => !r.approved);
  const avg = graded.length ? graded.reduce((a, r) => a + r.score, 0) / graded.length : null;
  const ungraded = rows.filter((r) => r.score == null);

  $("#tab").innerHTML = `
    ${key ? "" : '<div class="notice warn">Save an answer key first (tab 1). Grading needs it.</div>'}
    <div class="card">
      <div class="btn-row" style="justify-content:space-between">
        <div class="stats">
          <div class="stat"><div class="n">${rows.length}</div><div class="l">Submissions</div></div>
          <div class="stat"><div class="n">${graded.length}</div><div class="l">Graded</div></div>
          <div class="stat"><div class="n">${review.length}</div><div class="l">Need review</div></div>
          <div class="stat"><div class="n">${avg == null ? "–" : fmt(avg)}</div><div class="l">Average</div></div>
        </div>
        <div class="btn-row">
          <button class="btn" id="sync">↻ Fetch from Classroom</button>
          <button class="btn primary" id="grade-new" ${key && ungraded.length ? "" : "disabled"}>Grade ${ungraded.length} new</button>
          <button class="btn" id="grade-all" ${key && rows.length ? "" : "disabled"}>Re-grade all</button>
        </div>
      </div>
      <div id="progress" class="small muted"></div>
    </div>
    <div class="card">${rows.length ? `
      <table><thead><tr><th>Student</th><th>Status</th><th class="hide-sm">Files</th><th>Grade</th></tr></thead><tbody id="rows">
      ${rows.map((r, i) => `<tr class="clickable" data-i="${i}"><td>${esc(r.student)}</td><td>${STATUS[r.status] ?? esc(r.status)}</td>
        <td class="hide-sm">${r.files}${r.skipped_files?.length ? ` <span class="pill warn" title="${esc(r.skipped_files.join(", "))}">${r.skipped_files.length} unreadable</span>` : ""}</td>
        <td>${gradeCell(r)}</td></tr>
        <tr class="detail-row" data-for="${i}" hidden><td colspan="4"></td></tr>`).join("")}
      </tbody></table>` : '<p class="muted">No submissions yet. Click <b>Fetch from Classroom</b>.</p>'}</div>`;

  document.querySelectorAll("tr.clickable[data-i]").forEach((tr) => {
    tr.onclick = () => {
      const r = rows[tr.dataset.i];
      const d = $(`tr[data-for="${tr.dataset.i}"]`);
      d.hidden = !d.hidden;
      if (d.hidden) return;
      d.firstElementChild.innerHTML = detailHtml(r);
      const btn = d.querySelector(".approve");
      if (btn) btn.onclick = () => busy(btn, "Saving…", async () => {
        const score = parseFloat(d.querySelector(".override").value);
        await api(`/grades/${r.submission_id}/approve`, { json: score === r.score ? {} : { score } });
        toast(`Saved ${r.student}: ${fmt(score)}`); await show("grade");
      }).catch((e) => toast(e.message, true));
    };
  });

  $("#sync").onclick = (ev) => busy(ev.currentTarget, "Fetching…", async () => {
    let job = await api(`/courses/${courseId}/assignments/${workId}/sync`, { method: "POST" });
    const prog = $("#progress");
    while (job.status === "running") {
      const n = job.total == null ? "Listing submissions…" : `Fetched ${job.done} of ${job.total}${job.reused ? ` (${job.reused} already up to date)` : ""}`;
      prog.innerHTML = `<span class="spinner"></span> ${n}${job.current.length ? ` · downloading: ${esc(job.current.join(", "))}` : ""}
        <br><span class="small">Big PDFs and photos can take a while. If it stops part-way, click Fetch again: it carries on where it left off.</span>`;
      await new Promise((r) => setTimeout(r, 2000));
      try { job = await api(`/sync-jobs/${job.id}`); }
      catch (e) {
        if (e.status === 404 || e.status >= 500 || e.status === undefined) {
          await show("grade");
          $("#progress").innerHTML = `<div class="notice warn">${esc(e.status === 404 ? e.message : "Lost contact with the server (it may be restarting).")} Click <b>Fetch from Classroom</b> again to continue.</div>`;
          return;
        }
        throw e;
      }
    }
    if (job.status === "failed") throw new Error(job.error);
    toast(job.errors.length ? `Fetched ${job.done - job.errors.length} of ${job.total}; ${job.errors.length} failed` : `Fetched ${job.done} submission(s)`, job.errors.length > 0);
    await show("grade");
    if (job.errors.length) $("#progress").innerHTML = `<div class="notice bad">Couldn't fetch:<ul>${job.errors.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>Click Fetch again to retry; finished files are reused.</div>`;
  }).catch((e) => toast(e.message, true));

  const gradeMany = async (btn, list) => {
    const prog = $("#progress");
    let done = 0, failed = [];
    document.querySelectorAll("#sync, #grade-new, #grade-all").forEach((b) => (b.disabled = true));
    for (const r of list) {
      prog.innerHTML = `<span class="spinner"></span> Grading ${done + 1} of ${list.length}: ${esc(r.student)}… (free tier can pause for rate limits)`;
      try { await api("/grades", { json: { coursework_id: workId, submission_id: r.submission_id } }); }
      catch (e) { if (e.status === 401) return; failed.push(`${r.student}: ${e.message}`); }
      done++;
    }
    toast(failed.length ? `Graded ${done - failed.length}, ${failed.length} failed` : `Graded ${done}`, failed.length > 0);
    await show("grade");
    if (failed.length) $("#progress").innerHTML = `<div class="notice bad">Failed:<ul>${failed.map((f) => `<li>${esc(f)}</li>`).join("")}</ul></div>`;
  };
  $("#grade-new").onclick = (ev) => gradeMany(ev.currentTarget, ungraded);
  $("#grade-all").onclick = (ev) => {
    if (confirm("Re-grade every submission? Manual score changes will be replaced.")) gradeMany(ev.currentTarget, rows);
  };
}

/* ---------- tab 3: publish ---------- */
async function tabPublish({ courseId, workId, work }) {
  const rows = await api(`/grades/assignment/${workId}`);
  const approved = rows.filter((r) => r.score != null && r.approved).length;
  const pending = rows.filter((r) => r.score != null && !r.approved).length;
  $("#tab").innerHTML = `
    <div class="card">
      <h2>Send grades to Classroom</h2>
      <p>${approved} approved grade(s) ready${pending ? `, <span class="pill warn">${pending} still need review</span> (they'll be skipped)` : ""}.</p>
      ${work?.app_created
        ? '<p class="small muted">This assignment was created by the app, so grades go in through the Classroom API as <b>drafts</b>. You still return them to students in Classroom.</p>'
        : '<div class="notice warn">This assignment was created in Classroom, so Google doesn\'t let the app write its grades. Download the CSV below and enter the grades in Classroom, or run the browser publisher on your own computer (see README).</div>'}
      <div class="btn-row">
        <button class="btn" id="dry">Dry run (check only)</button>
        <button class="btn primary" id="live" ${work?.app_created ? "" : "disabled"}>Publish drafts</button>
      </div>
      <div id="job" style="margin-top:1rem"></div>
    </div>`;

  const run = (mode) => async (ev) => {
    if (mode === "live" && !confirm(`Write ${approved} draft grade(s) to Classroom?`)) return;
    await busy(ev.currentTarget, mode === "live" ? "Publishing…" : "Checking…", async () => {
      try {
        const { job_id } = await api("/publish", { json: { course_id: courseId, coursework_id: workId, mode } });
        let job;
        for (;;) {
          job = await api(`/publish/${job_id}`);
          $("#job").innerHTML = `<span class="spinner"></span> ${esc(job.status)}…`;
          if (!["queued", "running"].includes(job.status)) break;
          await new Promise((r) => setTimeout(r, 1500));
        }
        renderJob(job);
      } catch (e) { toast(e.message, true); }
    });
  };
  $("#dry").onclick = run("dry_run");
  $("#live").onclick = run("live");
}

function renderJob(job) {
  const badge = { ok: "ok", would_write: "info", skipped: "warn", mismatch: "bad", failed: "bad" };
  $("#job").innerHTML = `
    ${job.status === "done" ? "" : `<div class="notice bad">${esc(job.status)}${job.error ? `: ${esc(job.error)}` : ""}</div>`}
    ${job.csv_url ? `<p><a class="btn small" href="${esc(job.csv_url)}">⬇ Download grades CSV</a></p>` : ""}
    ${job.results?.length ? `<table><thead><tr><th>Student</th><th>Score</th><th>Result</th></tr></thead><tbody>
      ${job.results.map((r) => `<tr><td>${esc(r.student)}</td><td>${fmt(r.score)}</td>
        <td><span class="pill ${badge[r.result] ?? "info"}">${esc(r.result.replace("_", " "))}</span> <span class="small muted">${esc(r.detail)}</span></td></tr>`).join("")}
      </tbody></table>` : ""}`;
}

/* ---------- router ---------- */
async function route() {
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  try {
    if (!$("#account").innerHTML) await loadAccount();
    if (parts[0] === "c" && parts[2] === "a") await pageAssignment(parts[1], parts[3], parts[4] || "key");
    else if (parts[0] === "c") await pageAssignments(parts[1]);
    else await pageCourses();
  } catch (e) {
    if (e.status !== 401) $("#view").innerHTML = `<div class="notice bad">${esc(e.message)}</div><p><a href="#/">Back to classes</a></p>`;
  }
}
window.addEventListener("hashchange", route);
route();
