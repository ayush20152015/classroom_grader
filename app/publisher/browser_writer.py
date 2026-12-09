"""Publish by typing draft grades into Google Classroom (Playwright).

It opens the assignment's own Student work page directly from its address
(/c/<class>/a/<assignment>/submissions/...), types each grade into that student's
grade box and re-reads it. That page holds one assignment, so it stays fast in classes
with many assignments, where the Grades page can time out. If the Student work page
isn't recognised it falls back to the Grades page.

Rules: uses a saved, manually signed-in profile (never types passwords); enters
drafts only and never clicks "Return"; one student at a time with pauses; re-reads
every grade after typing it.
"""

from pathlib import Path

from app.publisher import browser_selectors as sel
from app.publisher.types import GradeToPublish, NeedsLogin, PublishResult

PAUSE_MS = 800
LOAD_TIMEOUT_MS = 90_000


def publish_browser(
    course_id: str,
    assignment_title: str,
    grades: list[GradeToPublish],
    dry_run: bool,
    shots_dir: Path,
    should_cancel=lambda: False,
    headless: bool = False,
    profile_dir: Path | None = None,
    coursework_id: str | None = None,
) -> list[PublishResult]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise RuntimeError('Playwright not installed: pip install -e ".[browser]" && playwright install chrome') from e

    if profile_dir is None:  # on the app's own machine; the helper passes its own folder
        from app.config import get_settings
        profile_dir = get_settings().classroom_profile_dir
    shots_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        ctx = open_profile(p, profile_dir, headless)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(30_000)
            names = [g.student for g in grades]
            why_not_assignment_page = ""
            if coursework_id and grades:
                try:
                    return _on_student_work(page, course_id, coursework_id, grades, dry_run, shots_dir, should_cancel)
                except _PageNotRecognised as e:  # try the Grades page instead
                    why_not_assignment_page = str(e)
                    diagnose(page, shots_dir, "assignment_page", names)
            try:
                return _on_gradebook(page, course_id, assignment_title, grades, dry_run, shots_dir, should_cancel)
            except NeedsLogin:
                raise
            except Exception as e:
                diagnose(page, shots_dir, "grades_page", names)
                why = str(e).splitlines()[0]
                if why_not_assignment_page:
                    raise LookupError(f"Assignment page: {why_not_assignment_page}. Grades page: {why}") from e
                raise
        finally:
            ctx.close()


class _PageNotRecognised(Exception):
    pass


_OUTLINE_JS = """(names) => {
  const out = ["URL: " + location.href, "TITLE: " + document.title];
  const desc = (el) => {
    const a = [el.tagName.toLowerCase()];
    for (const k of ["role", "aria-label", "type", "placeholder", "name", "jsname", "data-tooltip"]) {
      const v = el.getAttribute(k); if (v) a.push(`${k}="${v.slice(0, 60)}"`); }
    if (typeof el.className === "string" && el.className) a.push(`class="${el.className.slice(0, 60)}"`);
    return a.join(" ");
  };
  const inputs = [...document.querySelectorAll('input, textarea, [contenteditable="true"], [role="textbox"], [role="spinbutton"]')];
  out.push(`INPUTS (${inputs.length}):`);
  inputs.slice(0, 40).forEach((i) => out.push("  " + desc(i) + (i.value ? ` value="${String(i.value).slice(0, 20)}"` : "")));
  const roles = {};
  document.querySelectorAll("[role]").forEach((e) => { const r = e.getAttribute("role"); roles[r] = (roles[r] || 0) + 1; });
  out.push("ROLES: " + JSON.stringify(roles));
  for (const n of names.slice(0, 2)) {
    const hits = [...document.querySelectorAll("body *")].filter((e) => e.children.length === 0 &&
      e.textContent.trim().replace(/\\s+/g, " ") === n);
    out.push(`NAME "${n}": ${hits.length} match(es)`);
    hits.slice(0, 3).forEach((h, k) => {
      out.push(`  mention ${k + 1}:`);
      let e = h;
      for (let i = 0; i < 10 && e; i++, e = e.parentElement)
        out.push("    ^ " + desc(e) + ` [inputs inside: ${e.querySelectorAll("input").length}; text: "${(e.innerText || "").replace(/\\s+/g, " ").slice(0, 90)}"]`);
    });
  }
  const heads = [...document.querySelectorAll('[role="columnheader"]')].slice(0, 15)
    .map((h) => (h.innerText || "").replace(/\\s+/g, " ").slice(0, 70));
  if (heads.length) out.push("COLUMN HEADERS: " + JSON.stringify(heads));
  return out.join("\\n").slice(0, 15000);
}"""


def diagnose(page, shots_dir: Path, tag: str, names: list[str]) -> None:
    """Save what the browser saw (a screenshot and an outline of the page's structure),
    so a layout Classroom changed can be fixed. Kept next to the job's screenshots."""
    try:
        page.screenshot(path=str(shots_dir / f"{tag}.png"))
    except Exception:
        pass
    try:
        (shots_dir / f"{tag}.txt").write_text(page.evaluate(_OUTLINE_JS, names))
    except Exception as e:
        (shots_dir / f"{tag}.txt").write_text(f"URL: {getattr(page, 'url', '')}\ncould not read the page: {e}")


def _open(page, url: str) -> None:
    # Classroom keeps connections open, so never wait for "networkidle"
    page.goto(url, wait_until="domcontentloaded", timeout=LOAD_TIMEOUT_MS)
    if sel.is_login_page(page):
        raise NeedsLogin("Signed out of Google: sign in again in the helper's Chrome window")


def _on_student_work(page, course_id, coursework_id, grades, dry_run, shots_dir, should_cancel):
    _open(page, sel.student_work_url(course_id, coursework_id))
    try:
        sel.wait_for_student_work(page, grades[0].student, LOAD_TIMEOUT_MS)
    except Exception as e:
        if sel.is_login_page(page):
            raise NeedsLogin("Signed out of Google: sign in again in the helper's Chrome window") from e
        raise _PageNotRecognised(f"'{grades[0].student}' didn't appear within "
                                 f"{LOAD_TIMEOUT_MS // 1000} s (page: {page.url})") from e

    everyone = [g.student for g in grades]
    results: list[PublishResult] = []
    for g in grades:
        if should_cancel():
            results.append(PublishResult(g.submission_id, g.student, g.score, "skipped", "cancelled"))
            continue
        try:
            box = sel.student_grade_box(page, g.student, everyone)
            box.scroll_into_view_if_needed()
            if dry_run:
                current = sel.read_box(box)
                results.append(PublishResult(g.submission_id, g.student, g.score, "would_write",
                                             f"grade box found, currently '{current or 'empty'}'"))
                continue
            box.click()
            box.fill(f"{g.score:g}")
            box.press("Enter")
            page.wait_for_timeout(PAUSE_MS)  # let Classroom save the draft
            if sel.is_login_page(page):
                raise NeedsLogin("Signed out during publishing")
            shown = sel.read_box(sel.student_grade_box(page, g.student, everyone))
            ok = _same(shown, g.score)
            results.append(PublishResult(g.submission_id, g.student, g.score, "ok" if ok else "mismatch",
                                         "" if ok else f"grade box shows '{shown}'"))
        except NeedsLogin:
            raise
        except Exception as e:  # keep going for the other students
            results.append(_failed(page, g, e, shots_dir))
    if results and all(r.result == "failed" for r in results):
        # nobody's grade box found: the layout isn't what we expect
        raise _PageNotRecognised(f"no grade boxes found ({results[0].detail})")
    return results


def _on_gradebook(page, course_id, assignment_title, grades, dry_run, shots_dir, should_cancel):
    _open(page, sel.gradebook_url(course_id))
    grid = sel.wait_for_grid(page)
    col = sel.column_index(grid, assignment_title)
    results: list[PublishResult] = []
    for g in grades:
        if should_cancel():
            results.append(PublishResult(g.submission_id, g.student, g.score, "skipped", "cancelled"))
            continue
        try:
            cell = sel.grade_cell(grid, g.student, col)
            cell.scroll_into_view_if_needed()
            if dry_run:
                current = sel.read_cell_grade(cell)
                results.append(PublishResult(g.submission_id, g.student, g.score, "would_write",
                                             f"cell found, currently '{current or 'empty'}'"))
                continue
            box = sel.grade_input(page, cell)
            box.fill(f"{g.score:g}")
            box.press("Enter")
            page.wait_for_timeout(PAUSE_MS)  # let Classroom save
            if sel.is_login_page(page):
                raise NeedsLogin("Signed out during publishing")
            shown = sel.read_cell_grade(sel.grade_cell(grid, g.student, col))
            ok = _same(shown, g.score)
            results.append(PublishResult(g.submission_id, g.student, g.score, "ok" if ok else "mismatch",
                                         "" if ok else f"cell shows '{shown}'"))
        except NeedsLogin:
            raise
        except Exception as e:  # keep going for the other students
            results.append(_failed(page, g, e, shots_dir))
    return results


def _failed(page, g: GradeToPublish, e: Exception, shots_dir: Path) -> PublishResult:
    shot = shots_dir / f"err_{g.submission_id}.png"
    try:
        page.screenshot(path=str(shot))
    except Exception:
        shot = Path("")
    return PublishResult(g.submission_id, g.student, g.score, "failed", str(e).splitlines()[0][:300], str(shot))


def open_profile(p, profile_dir: Path, headless: bool = False):
    """The saved, signed-in profile in Google Chrome, or in Playwright's Chromium when
    Chrome isn't installed."""
    try:
        return p.chromium.launch_persistent_context(str(profile_dir), headless=headless, channel="chrome")
    except Exception:
        return p.chromium.launch_persistent_context(str(profile_dir), headless=headless)


def _same(shown: str, score: float) -> bool:
    try:
        return abs(float(shown) - score) < 1e-6
    except ValueError:
        return False
