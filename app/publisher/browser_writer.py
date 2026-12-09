"""Publish by typing draft grades into the Classroom Grades page (Playwright).

Rules: uses a saved, manually signed-in profile (never types passwords); enters
drafts only and never clicks "Return"; one cell at a time with pauses; re-reads
every cell after typing it.
"""

from pathlib import Path

from app.publisher import browser_selectors as sel
from app.publisher.types import GradeToPublish, NeedsLogin, PublishResult

PAUSE_MS = 800


def publish_browser(
    course_id: str,
    assignment_title: str,
    grades: list[GradeToPublish],
    dry_run: bool,
    shots_dir: Path,
    should_cancel=lambda: False,
    headless: bool = False,
    profile_dir: Path | None = None,
) -> list[PublishResult]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise RuntimeError('Playwright not installed: pip install -e ".[browser]" && playwright install chrome') from e

    if profile_dir is None:  # on the app's own machine; the helper passes its own folder
        from app.config import get_settings
        profile_dir = get_settings().classroom_profile_dir
    shots_dir.mkdir(parents=True, exist_ok=True)
    results: list[PublishResult] = []

    with sync_playwright() as p:
        ctx = open_profile(p, profile_dir, headless)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(sel.gradebook_url(course_id))
            page.wait_for_load_state("networkidle")
            if sel.is_login_page(page):
                raise NeedsLogin("Browser profile is signed out: run scripts/classroom_login.py")

            grid = sel.wait_for_grid(page)
            col = sel.column_index(grid, assignment_title)

            for g in grades:
                if should_cancel():
                    results.append(PublishResult(g.submission_id, g.student, g.score, "skipped", "cancelled"))
                    continue
                try:
                    cell = sel.grade_cell(grid, g.student, col)
                    cell.scroll_into_view_if_needed()
                    if dry_run:
                        current = sel.read_cell_grade(cell)
                        results.append(PublishResult(
                            g.submission_id, g.student, g.score, "would_write",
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
                    results.append(PublishResult(
                        g.submission_id, g.student, g.score, "ok" if ok else "mismatch",
                        "" if ok else f"cell shows '{shown}'"))
                except NeedsLogin:
                    raise
                except Exception as e:  # keep going for the other students
                    shot = shots_dir / f"err_{g.submission_id}.png"
                    page.screenshot(path=str(shot))
                    results.append(PublishResult(g.submission_id, g.student, g.score, "failed", str(e), str(shot)))
        finally:
            ctx.close()
    return results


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
