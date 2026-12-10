/* Classroom Grader web app: plain JS, no build step.
   Routes:  #/                      your classes
            #/c/{course}            assignments in a class
            #/c/{course}/a/{work}   one assignment: answer key, grading, publish
            #/connect               connect the Claude app (grading with Claude)
            #/storage               how full storage is; remove old assignments' data */

const $ = (sel, root = document) => root.querySelector(sel);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (n) => (n == null ? "–" : Number(n).toLocaleString(undefined, { maximumFractionDigits: 2 }));

// A stable hue per name, so each class/student keeps the same colour.
const hue = (str) => [...String(str)].reduce((h, c) => (h * 31 + c.charCodeAt(0)) % 360, 7);
const initials = (name) => String(name || "?").replace(/\(.*?\)/g, "").trim().split(/\s+/).slice(0, 2).map((w) => w[0]).join("").toUpperCase();
const avatar = (name, cls = "") => `<span class="avatar ${cls}" style="--h:${hue(name)}">${esc(initials(name))}</span>`;
// "Asha Rao 4-Yr B.Tech.: Electronics Engg.,IIT(BHU)" → name + programme
function splitName(full) {
  const m = String(full || "").match(/^(.*?)\s+(\d+-Yr\b.*)$/);
  return m ? [m[1], m[2]] : [String(full || ""), ""];
}
const who = (full) => {
  const [nm, sub] = splitName(full);
  return `<div class="who">${avatar(nm)}<div style="min-width:0"><div class="nm">${esc(nm)}</div>${sub ? `<div class="sub">${esc(sub)}</div>` : ""}</div></div>`;
};
const empty = (art, title, text) => `<div class="empty"><div class="art">${art}</div><h3>${esc(title)}</h3><p>${text}</p></div>`;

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
      <section class="hero">
        <div>
          <div class="eyebrow">For teachers on Google Classroom</div>
          <h1>Grade a whole class against your rubric.</h1>
          <p>Handwritten pages, PDFs and diagrams are read and marked criterion by criterion. You review, approve and publish.</p>
        </div>
        <div class="sheet" aria-hidden="true">
          <div class="stamp">18</div>
          <div class="ln"></div><div class="ln s"></div><div class="ln"></div>
          <span class="tick">✓ KVL loop 1 · 2/2</span>
          <div class="ln s"></div>
          <span class="tick">✓ Laplace form · 2/2</span>
        </div>
      </section>
      <section class="form">
        <h2>Welcome back</h2>
        <p class="muted" style="margin:0">Sign in with the Google account you teach with.</p>
        <a class="btn google" href="/auth/login">
          <svg viewBox="0 0 48 48" aria-hidden="true"><path fill="#FFC107" d="M43.6 20.5H42V20H24v8h11.3C33.7 32.7 29.2 36 24 36c-6.6 0-12-5.4-12-12s5.4-12 12-12c3.1 0 5.8 1.2 7.9 3.1l5.7-5.7C34 6.1 29.3 4 24 4 12.9 4 4 12.9 4 24s8.9 20 20 20 20-8.9 20-20c0-1.3-.1-2.4-.4-3.5z"/><path fill="#FF3D00" d="M6.3 14.7l6.6 4.8C14.7 15.1 19 12 24 12c3.1 0 5.8 1.2 7.9 3.1l5.7-5.7C34 6.1 29.3 4 24 4 16.3 4 9.7 8.3 6.3 14.7z"/><path fill="#4CAF50" d="M24 44c5.2 0 9.9-2 13.4-5.2l-6.2-5.2C29.2 35.1 26.7 36 24 36c-5.2 0-9.6-3.3-11.3-7.9l-6.5 5C9.5 39.6 16.2 44 24 44z"/><path fill="#1976D2" d="M43.6 20.5H42V20H24v8h11.3c-.8 2.2-2.2 4.2-4.1 5.6l6.2 5.2C37 39.2 44 34 44 24c0-1.3-.1-2.4-.4-3.5z"/></svg>
          Continue with Google
        </a>
        <ul class="features">
          <li>Marks only what your rubric says, with evidence for every mark</li>
          <li>Unclear answers are flagged for you, never guessed</li>
          <li>Grades go back to Classroom as drafts, or as a CSV</li>
        </ul>
        <p class="small muted" style="margin:0">Only accounts on this app's allow-list can sign in.</p>
      </section>
    </div>`;
}

let gradingMode = "gemini";
const claudeApp = () => gradingMode === "claude_app";

async function loadAccount() {
  const me = await api("/auth/me");
  gradingMode = me.grading_mode || "gemini";
  $("#account").innerHTML = `<a class="btn small ghost" href="#/storage" id="storage-link">Storage</a>${claudeApp() ? '<a class="btn small" href="#/connect">Connect Claude</a>' : ""}${avatar(me.email)}<span class="email">${esc(me.email)}</span><button class="btn small ghost" id="logout">Sign out</button>`;
  $("#logout").onclick = async () => { await api("/auth/logout", { method: "POST" }); cache.courses = null; cache.assignments = {}; showLogin(); };
}

/* ---------- storage: how full it is, and removing old assignments' data ---------- */
const mb = (b) => (b == null ? "–" : b >= 1024 ** 3 ? `${(b / 1024 ** 3).toFixed(2)} GB` : `${(b / 1024 ** 2).toFixed(b < 10 * 1024 ** 2 ? 1 : 0)} MB`);
const pct = (u) => Math.round((100 * u.used) / (u.limit || 1));

let lastStorage = null;
function storageBanner(s) {
  const el = $("#storage-banner");
  if (!el || !s) return;
  lastStorage = s;
  $("#storage-link")?.classList.toggle("alert", s.level !== "ok");
  if (s.level === "ok" || location.hash.startsWith("#/storage")) { el.innerHTML = ""; return; }
  const parts = [["database", "Database"], ["files", "File storage"]].filter(([k]) => s[k].level !== "ok")
    .map(([k, n]) => `${n} is ${pct(s[k])}% full (${mb(s[k].used)} of ${mb(s[k].limit)})`);
  el.innerHTML = `<div class="notice ${s.level === "full" ? "bad" : "warn"}"><b>Storage is almost full.</b> ${esc(parts.join("; "))}.
    When it is full, fetching and grading stop working. <a href="#/storage">Remove assignments you have finished grading →</a></div>`;
}
async function checkStorage() {
  try { storageBanner(await api("/storage/summary")); } catch { /* the banner is optional */ }
}

const meter = (label, u) => `
  <div class="meter-row"><div class="meter-head"><b>${label}</b><span>${mb(u.used)} of ${mb(u.limit)} · ${pct(u)}%</span></div>
    <div class="meter ${u.level}"><span style="width:${Math.min(100, pct(u))}%"></span></div></div>`;

async function pageStorage() {
  crumbs([{ label: "Classes", href: "#/" }, { label: "Storage" }]);
  $("#view").innerHTML = `<div class="skeleton w60"></div><div class="skeleton tall"></div>`;
  const s = await api("/storage");
  storageBanner(s);
  const ago = (t) => { if (!t) return "–"; const d = Math.floor((Date.now() - new Date(t)) / 864e5); return d <= 0 ? "today" : d === 1 ? "yesterday" : `${d} days ago`; };
  const status = (a) => a.files_removed && !a.student_files_bytes ? '<span class="pill info">Files removed</span>'
    : a.suggest_remove ? `<span class="pill warn">${a.published_at ? "Graded and sent" : `Not graded in ${s.idle_days}+ days`}</span>`
    : a.turned_in && a.graded < a.turned_in ? '<span class="pill">Still grading</span>' : "";
  const rows = s.assignments;
  $("#view").innerHTML = `
    <div class="page-head"><div><div class="eyebrow">Storage</div><h1>Stored data</h1>
      <p class="muted" style="margin:0">Students' work is copied here from Classroom so it can be graded. Once an assignment is graded, you can remove its copies to make room. Nothing in Google Classroom is changed.</p></div></div>
    <div class="card">${meter("Database", s.database)}${meter("File storage", s.files)}
      ${s.files.unmeasured ? `<p class="small muted">Still measuring ${s.files.unmeasured} older files: reload in a moment for the full total.</p>` : ""}
      <p class="small muted" style="margin-bottom:0">A warning shows at ${s.warn_pct}%. The limits are the free plans' sizes.</p></div>
    <div class="card"><h2>Assignments</h2>
      ${rows.length ? `<p class="small muted">Assignments marked in yellow are graded and haven't been used for a while (or their grades were sent to Classroom): they are the safe ones to clear first.</p>
      <div class="table-wrap"><table><thead><tr><th>Assignment</th><th>Graded</th><th class="hide-sm">Last used</th><th>Size</th><th></th></tr></thead><tbody>
      ${rows.map((a) => `<tr data-cw="${esc(a.coursework_id)}">
        <td><div class="nm"><a href="#/c/${esc(a.course_id)}/a/${esc(a.coursework_id)}">${esc(a.title || `Assignment ${a.coursework_id}`)}</a></div>
          <div class="small muted">${esc(a.course)}</div><div>${status(a)}</div></td>
        <td>${a.graded} of ${a.turned_in}${a.approved ? `<div class="small muted">${a.approved} approved</div>` : ""}</td>
        <td class="hide-sm">${ago(a.last_activity)}</td>
        <td>${mb(a.student_files_bytes + a.other_files_bytes)} files<div class="small muted">~${mb(a.database_bytes)} database</div></td>
        <td style="text-align:right;white-space:nowrap">
          <button class="btn small ${a.suggest_remove ? "primary" : ""}" data-act="files" ${a.student_files_bytes ? "" : "disabled"}>Remove students' files</button>
          <button class="btn small danger" data-act="all">Delete everything</button></td></tr>`).join("")}
      </tbody></table></div>` : empty("🗂️", "Nothing stored yet", "Assignments you fetch or grade will show up here.")}</div>`;
  document.querySelectorAll("tr[data-cw] button[data-act]").forEach((b) => (b.onclick = async (ev) => {
    const a = rows.find((r) => r.coursework_id === b.closest("tr").dataset.cw);
    const name = a.title || `Assignment ${a.coursework_id}`;
    const msg = b.dataset.act === "files"
      ? `Remove the students' files for "${name}"?\n\nGrades, feedback and the answer key are kept. To grade it again you would fetch the work from Classroom again.`
      : `Delete EVERYTHING this app stored for "${name}"?\n\nThis removes the students' files, all grades and feedback, and the answer key. It cannot be undone. Grades already sent to Classroom stay in Classroom.`;
    if (!confirm(msg)) return;
    if (b.dataset.act === "all" && prompt(`Type DELETE to delete everything for "${name}".`) !== "DELETE") return;
    let r;
    try {
      r = await busy(ev.currentTarget, "Removing…", () =>
        api(`/storage/assignments/${encodeURIComponent(a.coursework_id)}?scope=${b.dataset.act}`, { method: "DELETE" }));
    } catch (e) { toast(e.message, true); return; }
    toast(`Freed ${mb(r.bytes_freed)} of files`);
    cache.assignments = {};
    await pageStorage();
  }));
}

/* ---------- connect the Claude app ---------- */
async function pageConnect() {
  crumbs([{ label: "Classes", href: "#/" }, { label: "Connect Claude" }]);
  const st = await api("/connector");
  $("#view").innerHTML = `
    <div class="page-head"><div><div class="eyebrow">Grading with Claude</div><h1>Connect the Claude app</h1>
      <p class="muted" style="margin:0">Claude does the grading in your Claude desktop app. Do this once; it takes a minute.</p></div></div>
    <div class="card">
      <h2>1. Get your connector link</h2>
      ${st.connected ? `<p class="small muted">You have a link${st.last_used_at ? `, last used ${esc(new Date(st.last_used_at).toLocaleString())}` : ", not used yet"}. For safety it can't be shown again: make a new one if you need it (the old one stops working).</p>` : ""}
      <div class="btn-row"><button class="btn primary" id="mk">${st.connected ? "Make a new link" : "Create my link"}</button>
        ${st.connected ? '<button class="btn danger" id="rm">Disconnect</button>' : ""}</div>
      <div id="link"></div>
      <p class="small muted">The link lets Claude act as you in this app: your classes, answer keys, students' work and grades. Keep it private, like a password.</p>
    </div>
    <div class="card">
      <h2>2. Add it to Claude</h2>
      <ol class="steps">
        <li>Open the <b>Claude desktop app</b> (or claude.ai) and go to <b>Settings → Connectors</b>.</li>
        <li>Click <b>Add custom connector</b>. Name: <b>Classroom Grader</b>. URL: paste your link. Click <b>Add</b>.</li>
        <li>In a new chat, check <b>Classroom Grader</b> is switched on in the tools menu.</li>
      </ol>
      <p class="small muted">If your school's Claude workspace manages connectors, an admin may need to add it for you.</p>
    </div>
    <div class="card">
      <h2>3. Grade</h2>
      <ol class="steps">
        <li>Save the question and rubric on the assignment's <b>Answer key</b> tab here.</li>
        <li>In Claude, say for example: <span class="kbd">Grade the "Newton quiz" assignment in Physics 9.</span></li>
        <li>Claude fetches the work, grades every student against your rubric and saves the grades here. Watch them arrive on the <b>Grade</b> tab, approve anything flagged, then publish.</li>
      </ol>
    </div>
    <div class="card" id="helper-card"></div>`;
  helperCard();
  const make = async (ev) => {
    if (st.connected && !confirm("Make a new link? The current one will stop working in Claude until you update it there.")) return;
    await busy(ev.currentTarget, "Creating…", async () => {
      const { url } = await api("/connector", { method: "POST" });
      $("#link").innerHTML = `<div class="notice ok">Your link (copy it now; it won't be shown again):</div>
        <div class="btn-row" style="margin:.5rem 0 1rem"><input id="url" class="override" style="flex:1;min-width:16rem" readonly value="${esc(url)}">
        <button class="btn small primary" id="cp">Copy</button></div>`;
      $("#cp").onclick = async () => { await navigator.clipboard.writeText(url); toast("Copied"); };
      $("#url").onclick = (e) => e.target.select();
    });
  };
  $("#mk").onclick = make;
  if ($("#rm")) $("#rm").onclick = async () => {
    if (!confirm("Disconnect Claude? The link stops working.")) return;
    await api("/connector", { method: "DELETE" }); toast("Disconnected"); pageConnect();
  };
}

/* ---------- pages ---------- */
async function pageCourses() {
  crumbs([{ label: "Classes" }]);
  const list = await courses();
  $("#view").innerHTML = `
    <div class="page-head"><div><div class="eyebrow">Your classes</div><h1>Good to see you.</h1>
      <p class="muted" style="margin:0">Pick a class to set its answer key, grade submissions and send marks back.</p></div></div>
    ${list.length ? `<div class="grid">${list.map((c) => `
      <a class="card tile" style="--h:${hue(c.name)}" href="#/c/${esc(c.id)}">
        ${avatar(c.name)}
        <div class="title">${esc(c.name)}</div>
        <div class="meta"><span>ID ${esc(c.id)}</span><span class="go">Open →</span></div>
      </a>`).join("")}</div>`
      : `<div class="card">${empty("🏫", "No classes yet", "This Google account isn't a teacher in any Classroom class. Sign in with the account you teach with.")}</div>`}`;
}

async function pageAssignments(courseId) {
  const course = (await courses()).find((c) => c.id === courseId);
  crumbs([{ label: "Classes", href: "#/" }, { label: course?.name ?? courseId }]);
  const list = await assignments(courseId);
  $("#view").innerHTML = `
    <div class="page-head"><div><div class="eyebrow">Class</div><h1>${esc(course?.name ?? "Class")}</h1>
      <p class="muted" style="margin:0">${list.length} assignment${list.length === 1 ? "" : "s"}</p></div></div>
    <div class="card">${list.length ? `<div class="table-wrap">
      <table><thead><tr><th>Assignment</th><th>Points</th><th class="hide-sm">Grades go back via</th><th></th></tr></thead><tbody>
      ${list.map((a) => `<tr class="clickable" data-href="#/c/${esc(courseId)}/a/${esc(a.id)}">
        <td><div class="who"><span class="avatar" style="--h:${hue(a.title)};border-radius:10px">${esc(initials(a.title))}</span><span class="nm">${esc(a.title)}</span></div></td>
        <td>${fmt(a.max_points)}</td>
        <td class="hide-sm">${a.app_created ? '<span class="pill ok">Classroom API</span>' : '<span class="pill info">Publisher helper</span>'}</td>
        <td style="text-align:right"><span class="chev">›</span></td></tr>`).join("")}
      </tbody></table></div>` : empty("📄", "No assignments yet", "Create an assignment in Google Classroom and it will show up here.")}</div>`;
  document.querySelectorAll("tr[data-href]").forEach((tr) => (tr.onclick = () => (location.hash = tr.dataset.href)));
}

async function pageAssignment(courseId, workId, tab = "key") {
  const course = (await courses()).find((c) => c.id === courseId);
  const work = (await assignments(courseId)).find((a) => a.id === workId);
  crumbs([{ label: "Classes", href: "#/" }, { label: course?.name ?? courseId, href: `#/c/${courseId}` }, { label: work?.title ?? workId }]);
  $("#view").innerHTML = `
    <div class="page-head"><div><div class="eyebrow">${esc(course?.name ?? "Assignment")}</div><h1>${esc(work?.title ?? "Assignment")}</h1>
      <p class="muted" style="margin:0">${work?.max_points ? `Out of ${fmt(work.max_points)} points · ` : ""}${work?.app_created ? "Created by this app" : "Created in Classroom"}</p></div></div>
    <div class="tabs" role="tablist">
      <button data-tab="key" role="tab"><span class="step">1</span>Answer key</button>
      <button data-tab="grade" role="tab"><span class="step">2</span>Grade<span class="lbl-long">&nbsp;submissions</span></button>
      <button data-tab="publish" role="tab"><span class="step">3</span>Publish</button>
    </div>
    <div id="tab"></div>`;
  const show = async (name) => {
    document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
    history.replaceState(null, "", `#/c/${courseId}/a/${workId}/${name}`);
    $("#tab").innerHTML = '<div class="card"><div class="skeleton w60"></div><div class="skeleton w80"></div><div class="skeleton"></div></div>';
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
      <label class="check" style="display:flex;gap:.5rem;align-items:center;margin-bottom:.8rem"><input type="checkbox" id="multi" ${key?.questions?.length ? "checked" : ""}>
        <span>This assignment has several questions <span class="muted small">(each is graded on its own, with only its own reference pages: fewer tokens)</span></span></label>
      <div class="field"><label id="q-label">Question</label><textarea name="question" placeholder="What did you ask the students?">${esc(key?.question)}</textarea></div>
      <div class="field" id="single-ref"><label>Reference answer (optional)</label><textarea name="reference_answer" placeholder="A model answer helps the grader understand your rubric.">${esc(key?.reference_answer)}</textarea></div>
      <div id="questions" hidden>
        <div class="section-title"><h2>Questions</h2></div>
        <p class="hint" style="margin:0 0 .6rem">Label = how students number it on their sheet (e.g. 1, Q2, 3(a)). Reference files attached here are used only for that question.</p>
        <div id="q-list"></div>
        <div class="btn-row" style="margin:.5rem 0 1.5rem"><button type="button" class="btn small" id="add-q">+ Add question</button></div>
      </div>
      <div class="section-title"><h2>Rubric</h2><span class="rubric-total" id="rubric-total">Total <b id="rubric-sum">0</b></span></div>
      <p class="hint" style="margin:0 0 .6rem">One row per thing that earns marks. Be specific: the grader only awards what's written here.</p>
      <div class="table-wrap"><table class="rubric"><thead><tr><th></th><th class="qcol">Question</th><th>Criterion</th><th>Marks</th><th class="hide-sm">Diagram</th><th></th></tr></thead>
        <tbody id="rubric-rows"></tbody></table></div>
      <div class="btn-row" style="margin:.5rem 0 1.5rem"><button type="button" class="btn small" id="add-row">+ Add criterion</button></div>
      <div class="row">
        <div class="field"><label>Total marks</label><input type="number" step="any" min="0" name="total_marks" value="${esc(key?.total_marks ?? work?.max_points ?? "")}" required></div>
        <div class="field"><label>Minimum marks (for normalising, usually 0)</label><input type="number" step="any" min="0" name="min_marks" value="${esc(key?.min_marks ?? 0)}"></div>
      </div>
      <div class="field"><label id="shared-files-label">Reference diagrams / answer pages (images or PDF, optional)</label><input type="file" name="diagrams" multiple accept="image/*,application/pdf"></div>
      <div class="btn-row"><button class="btn primary" type="submit">Save answer key</button></div>
    </form>`;

  const tbody = $("#rubric-rows");
  let qn = 0;
  const qCards = () => [...document.querySelectorAll("#q-list .qcard")];
  const multiOn = () => $("#multi").checked;
  const qOptions = (sel) => qCards().map((c) => `<option value="${c.dataset.qid}" ${c.dataset.qid === sel ? "selected" : ""}>${esc(c.querySelector(".qlabel").value || c.dataset.qid)}</option>`).join("");
  const refreshSelects = () => tbody.querySelectorAll(".qsel").forEach((s) => { const v = s.value; s.innerHTML = qOptions(v); if (v) s.value = v; });
  const addQuestion = (q = {}) => {
    qn = Math.max(qn, ...qCards().map((c) => parseInt(c.dataset.qid.slice(1)) || 0)) + 1;
    const card = document.createElement("div");
    card.className = "qcard card"; card.dataset.qid = q.id || `q${qn}`;
    card.style.cssText = "padding:.8rem;margin-bottom:.6rem";
    card.innerHTML = `<div class="row"><div class="field" style="max-width:9rem"><label>Label</label><input type="text" class="qlabel" value="${esc(q.label ?? String(qn))}"></div>
      <div class="field"><label>Question</label><textarea class="qtext" rows="2">${esc(q.text)}</textarea></div></div>
      <div class="field"><label>Reference answer (optional)</label><textarea class="qref" rows="2">${esc(q.reference_answer)}</textarea></div>
      <div class="btn-row"><input type="file" class="qfiles" multiple accept="image/*,application/pdf"><span class="spacer"></span><button type="button" class="btn small danger">Remove question</button></div>`;
    card.querySelector(".danger").onclick = () => { card.remove(); refreshSelects(); };
    card.querySelector(".qlabel").oninput = refreshSelects;
    $("#q-list").appendChild(card); refreshSelects();
  };
  const showMulti = () => {
    const on = multiOn();
    $("#questions").hidden = !on; $("#single-ref").hidden = on;
    $("#q-label").textContent = on ? "Instructions for the whole assignment (optional)" : "Question";
    $("#shared-files-label").textContent = on ? "Reference files for several questions (each page is matched to its question)" : "Reference diagrams / answer pages (images or PDF, optional)";
    document.querySelectorAll(".qcol").forEach((td) => (td.hidden = !on));
    if (on && !qCards().length) { addQuestion(); addQuestion(); }
  };
  const addRow = (r = {}) => {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td class="idx"></td><td class="qcol"><select class="qsel">${qOptions(r.question_id)}</select></td><td><input type="text" class="crit" placeholder="e.g. States Newton's second law with the formula F = ma" value="${esc(r.criterion)}"></td>
      <td><input type="number" step="any" min="0" class="num marks" value="${esc(r.marks)}"></td>
      <td class="hide-sm"><input type="checkbox" class="diag" ${r.is_diagram ? "checked" : ""}></td>
      <td><button type="button" class="btn small danger" title="Remove">✕</button></td>`;
    tr.querySelector("button").onclick = () => { tr.remove(); sum(); };
    tr.querySelector(".crit").onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); addRow(); tbody.lastElementChild.querySelector(".crit").focus(); } };
    tr.querySelector(".marks").oninput = sum;
    tbody.appendChild(tr);
  };
  const sum = () => {
    const total = [...tbody.querySelectorAll(".marks")].reduce((a, i) => a + (parseFloat(i.value) || 0), 0);
    const target = parseFloat($("#key-form").elements.total_marks.value);
    $("#rubric-sum").textContent = Number.isFinite(target) ? `${fmt(total)} / ${fmt(target)}` : fmt(total);
    $("#rubric-total").className = "rubric-total" + (Number.isFinite(target) && total ? (Math.abs(total - target) < 1e-9 ? " match" : " off") : "");
    tbody.querySelectorAll("tr").forEach((tr, i) => (tr.firstElementChild.textContent = i + 1));
  };
  (key?.questions || []).forEach(addQuestion);
  rows.forEach(addRow); sum(); showMulti();
  $("#multi").onchange = showMulti;
  $("#add-q").onclick = () => addQuestion();
  $("#key-form").elements.total_marks.oninput = sum;
  $("#add-row").onclick = () => addRow();

  $("#key-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const form = ev.target;
    const multi = multiOn() && qCards().length > 1;
    const rubric = [...tbody.querySelectorAll("tr")]
      .map((tr, i) => ({ id: `c${i + 1}`, criterion: tr.querySelector(".crit").value.trim(), marks: parseFloat(tr.querySelector(".marks").value), is_diagram: tr.querySelector(".diag").checked,
        question_id: multi ? tr.querySelector(".qsel").value || null : null }))
      .filter((r) => r.criterion || r.marks);
    if (rubric.some((r) => !(r.marks > 0) || !r.criterion)) { toast("Each criterion needs a description and marks above 0", true); return; }
    const fd = new FormData();
    fd.append("rubric", JSON.stringify(rubric));
    ["question", "reference_answer", "total_marks", "min_marks"].forEach((n) => fd.append(n, form.elements[n].value));
    [...form.elements.diagrams.files].forEach((f) => fd.append("diagrams", f));
    if (multi) {
      const qs = qCards().map((c) => ({ id: c.dataset.qid, label: c.querySelector(".qlabel").value.trim(), text: c.querySelector(".qtext").value.trim(), reference_answer: c.querySelector(".qref").value.trim() }));
      fd.append("questions", JSON.stringify(qs));
      const forQ = [];
      qCards().forEach((c) => [...c.querySelector(".qfiles").files].forEach((f) => { fd.append("question_files", f); forQ.push(c.dataset.qid); }));
      fd.append("question_files_for", JSON.stringify(forQ));
    }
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
  if (r.score == null) return '<span class="muted small">Not graded</span>';
  const pct = r.max ? Math.max(0, Math.min(100, (r.score / r.max) * 100)) : 0;
  const flag = r.approved ? '<span class="pill ok">Approved</span>' : '<span class="pill warn">Review</span>';
  return `<div class="score"><span class="val">${fmt(r.score)}<small> / ${fmt(r.max)}</small></span>
    <span class="bar ${pct < 40 ? "low" : ""} hide-sm"><i style="width:${pct}%"></i></span>${flag}</div>`;
}

function detailHtml(r) {
  if (r.score == null) return '<p class="muted">Not graded yet.</p>';
  return `<div class="detail">
    ${r.feedback ? `<div class="notice ok">Feedback for the student: ${esc(r.feedback)}</div>` : ""}
    ${r.grading_mode === "verified_reuse" ? `<div class="notice info">Same marks as a similar answer (${esc(nameOf(r.representative_submission_id))}), after checking every criterion. Change the score if you disagree.</div>` : ""}
    ${r.shadow ? `<div class="small muted">Trial run: reusing the similar answer's marks would ${r.shadow.would_reuse ? `have given ${fmt(r.shadow.proposed_score)}` : "not have been allowed"} (${esc(r.shadow.why)}).</div>` : ""}
    ${r.parts?.length ? `<div class="small muted" style="margin-bottom:.4rem">${r.parts.map((p) => `Q${esc(p.label)}: ${fmt(p.score)}${p.grading_mode === "verified_reuse" ? ` (same as ${esc(nameOf(p.representative_submission_id))})` : ""}${p.pages?.pages?.length ? ` · pages ${p.pages.pages.join(", ")}` : p.pages?.why ? ` · ${esc(p.pages.why)}` : ""}`).join(" · ")}</div>` : ""}
    ${r.review_reasons?.length ? `<div class="notice warn">Why it needs review:<ul>${r.review_reasons.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></div>` : ""}
    ${r.breakdown.map((c) => `<div class="crit">
      <div class="mk">${fmt(c.awarded)}</div>
      <div class="head"><b>${esc(c.criterion_id)}</b>
        <span class="pill ${c.match === "equivalent" ? "ok" : c.match === "partial" ? "warn" : "bad"}">${esc(c.match.replace("_", " "))}</span>
        ${c.source === "interpreted" ? '<span class="pill info">interpreted</span>' : ""}</div>
      <div>${esc(c.reason)}</div>
      ${c.evidence ? `<div class="evidence small">“${esc(c.evidence)}”</div>` : "<div></div>"}</div>`).join("")}
    <div class="approve-bar">
      <label for="ov-${esc(r.submission_id)}">Final score</label>
      <input id="ov-${esc(r.submission_id)}" type="number" step="any" min="0" max="${esc(r.max)}" value="${esc(r.score)}" class="override">
      <span class="muted small">of ${fmt(r.max)}</span>
      <button class="btn small primary approve">${r.approved ? "Update score" : "Approve"}</button>
      <span class="spacer"></span>
      ${r.model ? `<span class="small muted">Graded by ${esc(r.model)}</span>` : ""}
    </div></div>`;
}

let names = {};
const nameOf = (id) => names[id] || "another student";

async function tabGrade({ courseId, workId, work, show }) {
  let key = null;
  try { key = await api(`/courses/${courseId}/assignments/${workId}/answer-key`); } catch (e) { if (e.status !== 404) throw e; }
  const rows = await api(`/grades/assignment/${workId}`);
  const graded = rows.filter((r) => r.score != null);
  const review = graded.filter((r) => !r.approved);
  const avg = graded.length ? graded.reduce((a, r) => a + r.score, 0) / graded.length : null;
  const ungraded = rows.filter((r) => r.score == null);
  names = Object.fromEntries(rows.map((r) => [r.submission_id, r.student]));

  $("#tab").innerHTML = `
    ${key ? "" : '<div class="notice warn">Save an answer key first (step 1). Grading needs it.</div>'}
    <div class="card">
      <div class="toolbar">
        <div class="stats">
          <div class="stat"><div class="n">${rows.length}</div><div class="l">Submissions</div></div>
          <div class="stat accent"><div class="n">${graded.length}</div><div class="l">Graded</div></div>
          <div class="stat ${review.length ? "warn" : ""}"><div class="n">${review.length}</div><div class="l">To review</div></div>
          <div class="stat"><div class="n">${avg == null ? "–" : fmt(avg)}</div><div class="l">Average</div></div>
        </div>
        <div class="btn-row">
          <button class="btn" id="sync">↻ Fetch from Classroom</button>
          ${claudeApp() ? "" : `<button class="btn primary" id="grade-new" ${key && ungraded.length ? "" : "disabled"}>Grade ${ungraded.length} new</button>
          <button class="btn" id="grade-all" ${key && rows.length ? "" : "disabled"}>Re-grade all</button>`}
        </div>
      </div>
      <div id="progress"></div>
    </div>
    ${claudeApp() ? claudePanel(work, ungraded.length, key) : ""}
    <div id="similar"></div>
    <div id="predict"></div>
    <div class="card">${rows.length ? `<div class="table-wrap">
      <table><thead><tr><th>Student</th><th class="hide-sm">Status</th><th class="hide-sm">Files</th><th>Grade</th><th></th></tr></thead><tbody id="rows">
      ${rows.map((r, i) => `<tr class="clickable" data-i="${i}"><td>${who(r.student)}</td><td class="hide-sm">${STATUS[r.status] ?? esc(r.status)}</td>
        <td class="hide-sm">${r.files}${r.skipped_files?.length ? ` <span class="pill warn" title="${esc(r.skipped_files.join(", "))}">${r.skipped_files.length} unreadable</span>` : ""}</td>
        <td>${gradeCell(r)}</td><td style="text-align:right"><span class="chev">›</span></td></tr>
        <tr class="detail-row" data-for="${i}" hidden><td colspan="5"></td></tr>`).join("")}
      </tbody></table></div>` : empty("📥", "No submissions yet", "Click <b>Fetch from Classroom</b> to bring in your students' work.")}</div>`;

  document.querySelectorAll("tr.clickable[data-i]").forEach((tr) => {
    tr.onclick = () => {
      const r = rows[tr.dataset.i];
      const d = $(`tr[data-for="${tr.dataset.i}"]`);
      d.hidden = !d.hidden;
      tr.classList.toggle("open", !d.hidden);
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

  // Fetching and grading run as jobs in the server's queue: progress survives a page
  // reload or a server restart, and leaving the page doesn't stop them.
  const watch = async (jobId, verb) => {
    const prog = $("#progress");
    document.querySelectorAll("#sync, #grade-new, #grade-all").forEach((b) => (b.disabled = true));
    sessionStorage.setItem(`job:${workId}`, JSON.stringify({ jobId, verb }));
    let job;
    for (;;) {
      try { job = await api(`/jobs/${jobId}`); }
      catch (e) {
        if (e.status === 401) return;
        prog.innerHTML = '<span class="spinner"></span> Reconnecting to the server…';
        await new Promise((r) => setTimeout(r, 5000));
        continue;
      }
      if (job.status !== "running") break;
      let n = job.total == null ? "Getting the list of submissions…" : `${verb} ${job.done} of ${job.total}`;
      if (job.waiting && job.resume_at) {
        const at = new Date(job.resume_at);
        const when = at.toDateString() === new Date().toDateString()
          ? at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
          : at.toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" });
        n += ` · <b>paused</b>: ${esc(job.wait_reason)}. ${job.waiting} left, resumes automatically at ${esc(when)}`;
      }
      prog.innerHTML = `<span class="spinner"></span> ${n}${job.current.length ? ` · now: ${esc(job.current.join(", "))}` : ""}
        <button class="btn small" id="cancel-job" style="margin-left:.5rem">Stop</button>
        <br><span class="small">This runs on the server: you can close this page and come back.</span>`;
      $("#cancel-job").onclick = () => api(`/jobs/${jobId}/cancel`, { method: "POST" }).then(() => toast("Stopping…"));
      await new Promise((r) => setTimeout(r, 2500));
    }
    sessionStorage.removeItem(`job:${workId}`);
    const failed = job.failed || [];
    if (job.status === "failed") toast(job.error || "Job failed", true);
    else toast(failed.length ? `${verb} ${job.done - failed.length} of ${job.total}; ${failed.length} failed` : `${verb} ${job.done}`, failed.length > 0);
    await show("grade");
    if (failed.length) $("#progress").innerHTML = `<div class="notice bad">Failed:<ul>${failed.map((f) => `<li>${esc(f)}</li>`).join("")}</ul>Run it again to retry only what's missing.</div>`;
  };

  $("#sync").onclick = async () => {
    try {
      const { job_id } = await api(`/courses/${courseId}/assignments/${workId}/sync`, { method: "POST" });
      await watch(job_id, "Fetched");
    } catch (e) { toast(e.message, true); }
  };
  const gradeJob = async (ids) => {
    try {
      const { job_id } = await api("/grades/batch", { json: { coursework_id: workId, submission_ids: ids } });
      await watch(job_id, "Graded");
    } catch (e) { toast(e.message, true); }
  };
  if ($("#grade-new")) $("#grade-new").onclick = () => gradeJob(null);
  if ($("#grade-all")) $("#grade-all").onclick = () => {
    if (confirm("Re-grade every submission? Manual score changes will be replaced.")) gradeJob(rows.map((r) => r.submission_id));
  };
  if ($("#cp-ask")) $("#cp-ask").onclick = async () => { await navigator.clipboard.writeText($("#ask").textContent); toast("Copied: paste it into Claude"); };
  // Claude saves grades from the Claude app: refresh this tab while it's open (not while a row is open).
  if (claudeApp()) {
    const before = JSON.stringify(rows.map((r) => [r.submission_id, r.score, r.approved]));
    clearTimeout(tabGrade._t);
    tabGrade._t = setTimeout(async function poll() {
      if (!location.hash.endsWith("/grade")) return;
      if (document.hidden || document.querySelector("tr.detail-row:not([hidden])")) { tabGrade._t = setTimeout(poll, 8000); return; }
      try {
        const now = await api(`/grades/assignment/${workId}`);
        if (JSON.stringify(now.map((r) => [r.submission_id, r.score, r.approved])) !== before) return show("grade");
      } catch (e) { /* try again */ }
      tabGrade._t = setTimeout(poll, 8000);
    }, 8000);
  }

  similarPanel(workId, key, show).catch(() => {});
  predictPanel(workId, key).catch(() => {});

  // Pick up a job that was still running when the page was left.
  const pending = JSON.parse(sessionStorage.getItem(`job:${workId}`) || "null");
  if (pending) watch(pending.jobId, pending.verb);
}

/* ---------- similar answers (REPRESENTATIVE_GRADING=shadow|on) ---------- */
/* Test predicted grades: replay on an assignment Claude already graded one by one. */
async function predictPanel(workId, key) {
  const box = $("#predict");
  if (!box || !key) return;
  const st = await api(`/prediction/${workId}`);
  if (!st.graded && st.graded !== null) { box.innerHTML = ""; return; }
  const read = st.transcribed + st.files_removed >= st.submissions;
  box.innerHTML = `<div class="card">
    <h2>Test predicted grades</h2>
    <p class="muted">Checks, on this already-graded assignment, how well grades could be predicted if Claude graded only some students:
      the rest get the average grade of the graded students whose answers say the most similar things (and have the same final answer).
      Nothing is changed.</p>
    <div class="btn-row" style="margin-bottom:.6rem">
      <label class="small" style="display:flex;align-items:center;gap:.4rem;white-space:nowrap">Claude grades <select id="pbudget" style="width:auto;margin:0">${[10, 15, 25, 35].map((b) => `<option ${b === 25 ? "selected" : ""}>${b}</option>`).join("")}</select>% of the class</label>
      <button class="btn" id="prun">Run the test</button>
      ${read ? "" : `<button class="btn ghost small" id="pprep" title="Reads each sheet once with a cheap AI model, so answers can also be compared by what they say">Also compare by text</button>`}
      <span class="small muted" id="pstat">${st.transcribed ? `${st.transcribed} of ${st.submissions} sheets read as text` : ""}</span>
    </div><div id="presult"></div></div>`;
  if ($("#pprep")) $("#pprep").onclick = (ev) => busy(ev.target, "Reading…", async () => {
    await api(`/prediction/${workId}/prepare`, { method: "POST" });
    for (let i = 0; i < 400; i++) {
      const now = await api(`/prediction/${workId}`);
      $("#pstat").textContent = `${now.transcribed} of ${now.submissions} sheets read as text`;
      if (now.transcribed + now.files_removed >= now.submissions || !now.job_id) break;
      await new Promise((res) => setTimeout(res, 4000));
    }
    await predictPanel(workId, key);
  }).catch((e) => toast(e.message, true));
  if ($("#prun")) $("#prun").onclick = (ev) => busy(ev.target, "Testing…", async () => {
    const b = $("#pbudget").value;
    $("#presult").innerHTML = replayHtml(await api(`/prediction/${workId}/replay?budget=${b}`), b);
  }).catch((e) => toast(e.message, true));
}

function replayHtml(r, b) {
  const line = (name, m) => !m ? "" : `<tr><td>${name}</td><td>${m.claude_graded}</td><td>${fmt(m.mean_error)}</td><td>${fmt(m.worst_error)}</td>
    <td>${m.within_1} of ${m.predicted}</td><td>${m.flagged}</td><td>${m.flagged ? `${fmt(m.mean_error_not_flagged)} / ${fmt(m.worst_error_not_flagged)}` : "–"}</td></tr>`;
  return r.questions.map((q) => `
    ${r.questions.length > 1 ? `<h3>Question ${esc(q.question)}</h3>` : ""}
    <div class="table-wrap"><table><thead><tr><th>Method</th><th>Graded by Claude</th><th>Average error</th><th>Worst error</th><th>Within 1 mark</th><th>Sent to you</th><th class="hide-sm">Error of the rest (avg / worst)</th></tr></thead><tbody>
      ${line("Representative × similarity (old idea)", q.methods.formula)}
      ${line(`By page images, ${b}%`, q.methods.pages?.[b])}
      ${line(`<b>By what the answers say, ${b}%</b>`, q.methods.text?.[b])}
    </tbody></table></div>
    ${(() => { const m = (q.methods.text || q.methods.pages || {})[b]; const u = m?.rounded_up; return u ? `<div class="notice ${u.below_real_grade_on_unseen ? "warn" : "ok"}">
      Rounded up (${q.methods.text ? "by text" : "by pages"}): every predicted grade gets +${fmt(u.margin)} marks, never above ${fmt(q.max_marks)}.
      Students then get on average ${fmt(u.avg_extra_marks)} marks more than their real grade (at most ${fmt(u.most_extra_marks)}).
      ${u.below_real_grade_on_unseen ? `Measured on other students, ${u.below_real_grade_on_unseen} of ${u.of} would still get less than their real grade, by at most ${fmt(u.most_below_on_unseen)} marks.` : "Checked on students the margin wasn't measured on: none got less than their real grade."}</div>` : ""; })()}
    ${q.methods.text ? `<p class="small muted">By what the answers say, other budgets: ${Object.entries(q.methods.text).map(([k, m]) => `${k}% → average error ${fmt(m.mean_error)}, worst ${fmt(m.worst_error)}`).join(" · ")}. Out of ${fmt(q.max_marks)} marks.</p>` : ""}`).join("")
    + (r.students ? `<details><summary>Every student (${r.students.length}), biggest errors first</summary><div class="table-wrap"><table>
      <thead><tr><th>Student</th><th>Real grade</th><th>Predicted</th><th>Rounded up</th><th class="hide-sm">Most like</th></tr></thead><tbody>
      ${r.students.map((s) => `<tr><td>${esc(s.student)}${s.reasons.length ? `<div class="small muted">would go to you: ${esc(s.reasons.join("; "))}</div>` : ""}</td>
        <td>${fmt(s.actual)}</td><td>${s.graded_by_claude ? '<span class="pill info">graded by Claude</span>' : fmt(s.predicted)}</td>
        <td>${s.graded_by_claude ? "" : `${fmt(s.given)} <span class="small muted">(${s.given_minus_real >= 0 ? "+" : ""}${fmt(s.given_minus_real)})</span>`}</td><td class="hide-sm small">${esc((s.like || []).join(", "))}</td></tr>`).join("")}
      </tbody></table></div></details>` : "");
}

async function similarPanel(workId, key, show) {
  const g = await api(`/grouping/${workId}`);
  const box = $("#similar");
  const u = g.usage || {};
  const usageLine = u.total && u.total.input_tokens
    ? `<p class="small muted">Tokens used on this assignment: ${fmt(u.total.input_tokens)} in, ${fmt(u.total.output_tokens)} out${Object.values(u.by_step || {}).some((x) => x.estimated) ? " (partly estimated)" : ""}${u.tokens_per_graded_submission ? ` · about ${fmt(u.tokens_per_graded_submission)} per graded student` : ""}.</p>` : "";
  if (!box) return;
  if (g.mode === "off") { box.innerHTML = usageLine ? `<div class="card">${usageLine}</div>` : ""; return; }
  const runs = g.questions ? g.questions.filter((q) => q.clusters) : g.run ? [g.run] : [];
  const run = runs[0];
  const ev = g.run?.evaluation;
  const person = (m) => `${esc(m.student)}${m.score == null ? "" : ` <span class="muted small">${fmt(m.score)}${m.grading_mode === "verified_reuse" ? " ✓same" : ""}</span>`}`;
  box.innerHTML = `<div class="card">
    <h2>Similar answers</h2>
    <p class="muted">Groups students whose answers look alike. One answer per group is graded in full; each other answer is
      checked against it criterion by criterion and ${g.mode === "on" ? "gets the same marks only if every criterion matches; otherwise it is graded in full" : "is still graded in full (trial mode: we only record what reuse would have done)"}.</p>
    <div class="btn-row" style="margin-bottom:.6rem">
      <button class="btn" id="find-similar" ${key ? "" : "disabled"}>Find similar answers</button>
      <span class="small muted">${g.embedded} of ${g.submissions} answers analysed</span>
    </div>
    ${run ? `${runs.map((r) => `${r.question ? `<h3 style="margin:.8rem 0 .3rem">Question ${esc(r.question)}</h3>` : ""}
      <p class="small muted">${r.clusters.length} group(s), ${r.outliers.length} answer(s) graded on their own.</p>
      ${r.clusters.map((c) => `<details><summary><b>Group ${esc(c.cluster_id)}</b> · ${c.members.length} students · graded in full: ${esc(c.representative.student)}</summary>
        <ul>${c.members.map((m) => `<li>${person(m)} <span class="muted small">similarity ${fmt(m.similarity)}</span></li>`).join("")}</ul></details>`).join("")}
      ${r.outliers.length ? `<details><summary>Graded on their own (${r.outliers.length})</summary><ul>${r.outliers.map((o) => `<li>${person(o)} <span class="muted small">${esc(o.reason)}</span></li>`).join("")}</ul></details>` : ""}`).join("")}
      ${ev && (ev.members_compared || ev.reused_grades || ev.shadow_would_reuse) ? `<p class="small muted">Check against your approved grades:
        ${ev.cluster_purity != null ? `same total as the group's graded answer ${fmt(ev.cluster_purity * 100)}%` : ""}
        ${ev.false_equivalence_rate != null ? ` · reused marks you changed ${fmt(ev.false_equivalence_rate * 100)}%` : ""}
        ${ev.shadow_false_equivalence_rate != null ? ` · trial: reuse would have been wrong ${fmt(ev.shadow_false_equivalence_rate * 100)}%` : ""}</p>` : ""}`
      : '<p class="small muted">No groups yet. Fetch the submissions, then click <b>Find similar answers</b>. Grading then uses the groups automatically.</p>'}
    ${usageLine}
  </div>`;
  $("#find-similar").onclick = (ev) => busy(ev.target, "Analysing…", async () => {
    const r = await api(`/grouping/${workId}/embed`, { method: "POST" });
    if (r.queued) {
      for (let i = 0; i < 120; i++) {
        const now = await api(`/grouping/${workId}`);
        $("#find-similar").nextElementSibling.textContent = `${now.embedded} of ${now.submissions} answers analysed`;
        if (now.embedded >= now.submissions) break;
        await new Promise((res) => setTimeout(res, 3000));
      }
    }
    await api(`/grouping/${workId}/cluster`, { json: {} });
    toast("Grouped similar answers"); await show("grade");
  }).catch((e) => toast(e.message, true));
}

function claudePanel(work, ungraded, key) {
  const ask = `Grade the "${work?.title ?? "assignment"}" assignment with Classroom Grader.`;
  return `<div class="card">
    <h2>Grade with Claude</h2>
    ${key ? "" : '<div class="notice warn">Save the answer key first (step 1): Claude grades against it.</div>'}
    <p class="muted">Open your Claude app (with the Classroom Grader connector on) and ask:</p>
    <div class="btn-row" style="margin-bottom:.6rem"><span class="kbd" id="ask">${esc(ask)}</span><button class="btn small" id="cp-ask">Copy</button></div>
    <p class="small muted">${ungraded ? `${ungraded} submission(s) not graded yet. ` : ""}Grades appear here as Claude saves them; this page refreshes by itself.
      Not connected yet? <a href="#/connect">Connect Claude</a>.</p>
  </div>`;
}

/* ---------- publisher helper (types grades into Classroom from the teacher's computer) ---------- */
async function helperCard() {
  const st = await api("/helper/key");
  const state = st.online ? '<span class="pill ok">Running</span>'
    : st.connected ? '<span class="pill warn">Not running</span>' : '<span class="pill info">Not set up</span>';
  $("#helper-card").innerHTML = `
    <h2>4. Write grades into Classroom ${state}</h2>
    <p class="muted">For assignments created in Classroom, Google lets only a signed-in browser enter grades. The
      <b>Classroom Grader helper</b> does that from your computer: it opens Chrome, types each approved grade into the
      gradebook as a <b>draft</b> and checks it. It never presses Return and never sees your password.</p>
    ${st.connected
      ? `<p class="small muted">Set up${st.last_used_at ? `; last seen ${esc(new Date(st.last_used_at).toLocaleString())}` : ""}. To start it, double-click <b>Classroom Grader helper</b> on your Desktop and leave its window open while you publish.</p>`
      : ""}
    <div class="btn-row"><button class="btn ${st.connected ? "" : "primary"}" id="hk">${st.connected ? "Set it up again" : "Set up on this computer"}</button>
      ${st.connected ? '<button class="btn danger" id="hrm">Remove</button>' : ""}</div>
    <div id="helper-setup"></div>`;
  $("#hk").onclick = async (ev) => {
    if (st.connected && !confirm("Make a new helper key? The helper already set up stops working until you run the new command.")) return;
    await busy(ev.currentTarget, "Creating…", async () => {
      const k = await api("/helper/key", { method: "POST" });
      const isWin = navigator.userAgent.includes("Windows");
      const block = (id, title, how, cmd) => `
        <h3 style="margin:1rem 0 .3rem">${title}</h3>
        <p class="small muted" style="margin:0 0 .4rem">${how}</p>
        <div class="btn-row"><input id="${id}" class="override" style="flex:1;min-width:16rem;font-family:monospace" readonly value="${esc(cmd)}">
          <button class="btn small primary" data-copy="${id}">Copy</button></div>`;
      const mac = block("cmd-mac", "Mac", "Open <b>Terminal</b> (press ⌘ Space, type Terminal, press Enter), paste this and press Enter:", k.mac);
      const win = block("cmd-win", "Windows", "Open <b>PowerShell</b> (Start menu, type PowerShell, press Enter), paste this and press Enter:", k.windows);
      $("#helper-setup").innerHTML = `
        <div class="notice ok">Your setup command (it contains your helper key: don't share it):</div>
        ${isWin ? win + mac : mac + win}
        <ol class="steps" style="margin-top:1rem">
          <li>It installs the helper (a few minutes the first time; it needs Python 3.10+, and says where to get it if missing).</li>
          <li>A Chrome window opens: <b>sign in to your school Google account</b> once. It stays signed in for next time.</li>
          <li>Leave the helper's window open. When you publish, it picks the job up within a few seconds.</li>
          <li>Next time, start it with <b>Classroom Grader helper</b> on your Desktop.</li>
        </ol>
        <p class="small muted">Or ask Claude (in the Claude desktop app, with access to your computer) to run the command for you.</p>`;
      $("#helper-setup").querySelectorAll("[data-copy]").forEach((b) => {
        b.onclick = async () => { await navigator.clipboard.writeText($("#" + b.dataset.copy).value); toast("Copied"); };
      });
    });
  };
  if ($("#hrm")) $("#hrm").onclick = async () => {
    if (!confirm("Remove the helper? It stops working on your computer.")) return;
    await api("/helper/key", { method: "DELETE" }); toast("Removed"); helperCard();
  };
}

/* ---------- tab 3: publish ---------- */
// The assignment's own Student work page in Classroom (ids are base64 in its addresses)
const classroomId = (id) => (/^\d+$/.test(id) ? btoa(id).replace(/=+$/, "") : id);
const studentWorkUrl = (courseId, workId) =>
  `https://classroom.google.com/u/0/c/${classroomId(courseId)}/a/${classroomId(workId)}/submissions/by-status/and-sort-last-name/all`;

async function tabPublish({ courseId, workId, work }) {
  const [rows, helper] = await Promise.all([api(`/grades/assignment/${workId}`), work?.app_created ? null : api("/helper/key")]);
  const approved = rows.filter((r) => r.score != null && r.approved).length;
  const pending = rows.filter((r) => r.score != null && !r.approved).length;
  $("#tab").innerHTML = `
    <div class="card">
      <h2>Send grades to Classroom</h2>
      <div class="stats" style="margin-bottom:1.1rem">
        <div class="stat accent"><div class="n">${approved}</div><div class="l">Ready to send</div></div>
        <div class="stat ${pending ? "warn" : ""}"><div class="n">${pending}</div><div class="l">Still to review</div></div>
      </div>
      ${pending ? `<p class="small muted">Grades still waiting for your review are skipped.</p>` : ""}
      ${work?.app_created
        ? '<p class="small muted">This assignment was created by the app, so grades go in through the Classroom API as <b>drafts</b>. You still return them to students in Classroom.</p>'
        : helper?.online
          ? '<div class="notice ok">This assignment was created in Classroom, so the <b>Classroom Grader helper</b> on your computer (running now) types the grades into the gradebook as <b>drafts</b>. You still return them to students in Classroom.</div>'
          : `<div class="notice warn">This assignment was created in Classroom, so the grades are typed into the gradebook by the <b>Classroom Grader helper</b> on your computer, and it isn't running. ${helper?.connected ? "Double-click <b>Classroom Grader helper</b> on your Desktop" : '<a href="#/connect">Set it up</a> (once)'}; jobs wait here until it starts.</div>`}
      <div class="btn-row">
        <button class="btn" id="dry">Check first (dry run)</button>
        <button class="btn primary" id="live">Publish drafts</button>
        <a class="btn" href="${esc(studentWorkUrl(courseId, workId))}" target="_blank" rel="noopener">Open in Classroom ↗</a>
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
          if (!$("#job")) return;  // the teacher left the page
          if (job.status === "waiting_for_helper") renderWaiting(job, work);
          else ($("#job").dataset.waiting = "", $("#job").innerHTML = `<div id="progress"><span class="spinner"></span> ${job.status === "queued" ? "Waiting for a worker…"
            : job.method === "helper" ? "The helper is typing the grades into Classroom (watch its Chrome window)…" : "Working…"}</div>`);
          if (!["queued", "running", "waiting_for_helper"].includes(job.status)) break;
          await new Promise((r) => setTimeout(r, 1500));
        }
        renderJob(job, work);
      } catch (e) { toast(e.message, true); }
    });
  };
  $("#dry").onclick = run("dry_run");
  $("#live").onclick = run("live");
}

function renderWaiting(job, work) {
  if ($("#job").dataset.waiting === String(job.job_id)) return;  // don't close "enter them yourself" while polling
  $("#job").dataset.waiting = job.job_id;
  const ask = `Enter the approved grades for "${work?.title ?? "this assignment"}" in my Classroom gradebook with Classroom Grader.`;
  $("#job").innerHTML = `<div id="progress"><span class="spinner"></span> Waiting for the <b>Classroom Grader helper</b> on your computer.
      Start it with <b>Classroom Grader helper</b> on your Desktop (or <a href="#/connect">set it up</a>); it picks this up within seconds.</div>
    <details style="margin-top:.8rem"><summary class="small">Or enter them yourself</summary>
      <div class="btn-row" style="margin:.8rem 0">
        <a class="btn small" href="${esc(job.student_work_url)}" target="_blank" rel="noopener">Open this assignment in Classroom ↗</a>
        ${job.csv_url ? `<a class="btn small" href="${esc(job.csv_url)}">⬇ Download grades CSV</a>` : ""}
      </div>
      ${claudeApp() ? `<p class="small muted">or ask Claude with Claude in Chrome on: <span class="kbd">${esc(ask)}</span></p>` : ""}
      ${resultsTable(job)}
    </details>`;
}

function resultsTable(job) {
  const badge = { ok: "ok", would_write: "info", waiting: "info", skipped: "warn", mismatch: "bad", failed: "bad" };
  return job.results?.length ? `<div class="table-wrap"><table><thead><tr><th>Student</th><th>Score</th><th>Result</th></tr></thead><tbody>
      ${job.results.map((r) => `<tr><td>${who(r.student)}</td><td><span class="score"><span class="val">${fmt(r.score)}</span></span></td>
        <td><span class="pill ${badge[r.result] ?? "info"}">${esc(r.result.replaceAll("_", " "))}</span> <span class="small muted">${esc(r.detail)}</span></td></tr>`).join("")}
      </tbody></table></div>` : "";
}

function renderJob(job, work) {
  const helper = job.method === "helper";
  $("#job").dataset.waiting = "";
  const problem = {
    needs_login: "The helper's Google sign-in has expired. Sign in again in the Chrome window it opened, then run this again.",
    cancelled: "Cancelled.",
  }[job.status];
  $("#job").innerHTML = `
    ${job.status === "done" ? `<div class="notice ok">${job.mode === "live"
        ? `Draft grades written to Classroom${helper ? " by the helper" : ""}. Return them to students from Classroom.`
        : `Check finished${helper ? ": the helper found the gradebook cells below" : ""}. Nothing was written to Classroom.`}</div>`
      : `<div class="notice bad">${esc(problem ?? job.status)}${job.error && !problem ? `: ${esc(job.error)}` : ""}</div>`}
    ${job.diagnostics?.length ? diagnosticsPanel(job) : ""}
    ${job.csv_url ? `<p><a class="btn small" href="${esc(job.csv_url)}">⬇ Download grades CSV</a></p>` : ""}
    ${resultsTable(job)}`;
}

function diagnosticsPanel(job) {
  const label = { assignment_page: "The assignment's page in Classroom", grades_page: "The Grades page" };
  const pages = [...new Set(job.diagnostics.map((d) => d.name.split(".")[0]))];
  return `<details class="card" style="margin:1rem 0;padding:1rem" open><summary><b>What the helper saw</b>
      <span class="small muted">(send these to whoever maintains this app if the helper can't find the grade boxes)</span></summary>
    ${pages.map((p) => {
      const png = job.diagnostics.find((d) => d.name === `${p}.png`);
      const txt = job.diagnostics.find((d) => d.name === `${p}.txt`);
      return `<h3 style="margin:1rem 0 .4rem">${esc(label[p] ?? p)}</h3>
        ${png ? `<a href="${esc(png.url)}" target="_blank" rel="noopener"><img src="${esc(png.url)}" alt="Screenshot of ${esc(label[p] ?? p)}" style="max-width:100%;border:1px solid var(--line, #ccc);border-radius:8px"></a>` : ""}
        ${txt ? `<p><a class="btn small" href="${esc(txt.url)}" target="_blank" rel="noopener">Page outline (text)</a></p>` : ""}`;
    }).join("")}
  </details>`;
}

/* ---------- router ---------- */
async function route() {
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  try {
    if (!$("#account").innerHTML) { await loadAccount(); checkStorage(); }
    if (parts[0] === "connect") await pageConnect();
    else if (parts[0] === "storage") await pageStorage();
    else if (parts[0] === "c" && parts[2] === "a") await pageAssignment(parts[1], parts[3], parts[4] || "key");
    else if (parts[0] === "c") await pageAssignments(parts[1]);
    else await pageCourses();
    if (parts[0] !== "storage") storageBanner(lastStorage);
  } catch (e) {
    if (e.status !== 401) $("#view").innerHTML = `<div class="notice bad">${esc(e.message)}</div><p><a href="#/">Back to classes</a></p>`;
  }
}
window.addEventListener("hashchange", route);
route();
