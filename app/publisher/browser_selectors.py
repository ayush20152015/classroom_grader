"""Where things are on the Classroom Grades page.

Google does not document this page and changes it without notice, so every
selector lives in this one file. These are a best-effort starting point based on
the page's accessible roles (grid / row / gridcell) and visible text. Before the
first live run, record yourself entering one grade and adjust what differs:

    playwright codegen --user-data-dir=./classroom_profile \
        https://classroom.google.com/u/0/c/ODcxMDIyOTQ1NTUw/gb/sort-name/default

Then run a dry run: it reports, per student, whether the cell was found.
"""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # Playwright is optional; only needed when actually publishing
    from playwright.sync_api import Locator, Page


def encode_id(numeric_id: str) -> str:
    """Classroom addresses use base64 of the numeric id ('871022945550' -> 'ODcxMDIyOTQ1NTUw')."""
    s = str(numeric_id).strip()
    return base64.b64encode(s.encode()).decode().rstrip("=") if s.isdigit() else s


def gradebook_url(course_id: str, account_index: int = 0) -> str:
    return f"https://classroom.google.com/u/{account_index}/c/{encode_id(course_id)}/gb/sort-name/default"


def student_work_url(course_id: str, coursework_id: str, account_index: int = 0) -> str:
    """The assignment's own Student work page: one assignment only, so it loads fast
    even in classes with many assignments (unlike the Grades page)."""
    return (f"https://classroom.google.com/u/{account_index}/c/{encode_id(course_id)}"
            f"/a/{encode_id(coursework_id)}/submissions/by-status/and-sort-last-name/all")


def is_login_page(page: Page) -> bool:
    return "accounts.google.com" in page.url


def wait_for_grid(page: Page) -> Locator:
    grid = page.get_by_role("grid").first
    grid.wait_for(state="visible", timeout=90_000)
    return grid


def column_index(grid: Locator, assignment_title: str) -> int:
    """Index of the assignment's column among the header cells."""
    headers = grid.get_by_role("columnheader")
    texts = [headers.nth(i).inner_text() for i in range(headers.count())]
    matches = [i for i, t in enumerate(texts) if header_matches(t, assignment_title)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise LookupError(f"{len(matches)} columns match '{assignment_title}' on the Grades page")
    shown = "; ".join(" ".join(t.split())[:40] for t in texts[:6])
    raise LookupError(f"Assignment column '{assignment_title}' not found on the Grades page "
                      f"(first columns: {shown or 'none'})")


def header_matches(header: str, title: str) -> bool:
    """Classroom shortens long titles in column headers ("29 July 2026: Solve us…") and
    adds the due date and points on other lines."""
    t = " ".join(title.lower().split())
    for line in header.splitlines():
        h = " ".join(line.lower().split()).rstrip("…").rstrip(".").strip()
        if not h:
            continue
        if t in h or (len(h) >= 12 and t.startswith(h)):
            return True
    return False


def student_row(grid: Locator, student_name: str) -> Locator:
    rows = grid.get_by_role("row").filter(has_text=student_name)
    n = rows.count()
    if n == 0:
        raise LookupError(f"Row for '{student_name}' not found")
    if n > 1:
        raise LookupError(f"{n} rows match '{student_name}': ambiguous, skipping")
    return rows.first


def grade_cell(grid: Locator, student_name: str, col: int) -> Locator:
    # the row's first cell is the student name (a rowheader), so grid cells
    # line up with the column headers after it
    cells = student_row(grid, student_name).locator('[role="gridcell"], [role="rowheader"]')
    return cells.nth(col)


def grade_input(page: Page, cell: Locator) -> Locator:
    """Clicking a grade cell turns it into a text box."""
    cell.click()
    box = cell.locator("input")
    if box.count() == 0:
        box = page.locator("input:focus")
    box.first.wait_for(state="visible", timeout=5_000)
    return box.first


def read_cell_grade(cell: Locator) -> str:
    # cells show e.g. "8/10" or "8\nDraft"; take the first number
    text = cell.inner_text().strip().split("\n")[0]
    return text.split("/")[0].strip()


# ---------- Student work page (one assignment) ----------
# Each student in the list has a grade box ("__/10"). Typing a number there and
# pressing Enter saves a draft grade; it is not returned to the student.

GRADE_BOX = 'input:not([type="checkbox"]):not([type="radio"]):not([type="hidden"]):not([type="search"])'


def _xpath_literal(s: str) -> str:
    if "'" not in s:
        return f"'{s}'"
    if '"' not in s:
        return f'"{s}"'
    return "concat(" + ", \"'\", ".join(f"'{part}'" for part in s.split("'")) + ")"


def _name_nodes(page: Page, student: str) -> Locator:
    """The innermost elements whose whole text is the student's name."""
    lit = _xpath_literal(" ".join(student.split()))
    return page.locator(f"xpath=//*[normalize-space(.)={lit} and not(.//*[normalize-space(.)={lit}])]")


def wait_for_student_work(page: Page, any_student: str, timeout: int = 90_000) -> None:
    _name_nodes(page, any_student).first.wait_for(state="attached", timeout=timeout)


def _load_more(page: Page) -> None:
    """The student list loads as it scrolls: scroll every scrollable area down."""
    page.evaluate("""() => { for (const el of document.querySelectorAll('*')) {
        if (el.scrollHeight > el.clientHeight + 20 && getComputedStyle(el).overflowY.match(/auto|scroll/))
            el.scrollTop = el.scrollHeight; } window.scrollTo(0, document.body.scrollHeight); }""")
    page.wait_for_timeout(700)


def student_grade_box(page: Page, student: str, scroll_tries: int = 8) -> Locator:
    """The grade box in this student's entry on the Student work page."""
    for attempt in range(scroll_tries + 1):
        names = _name_nodes(page, student)
        boxes = []
        for i in range(names.count()):
            entry = names.nth(i).locator(f"xpath=ancestor::*[.//{_GRADE_BOX_XPATH}][1]")
            if entry.count():
                boxes.append(entry.first.locator(GRADE_BOX).first)
        if len(boxes) == 1:
            return boxes[0]
        if len(boxes) > 1:
            raise LookupError(f"{len(boxes)} students are listed as '{student}': ambiguous, skipped")
        _load_more(page)
    raise LookupError(f"'{student}' not found on the assignment's Student work page")


_GRADE_BOX_XPATH = ("input[not(@type='checkbox') and not(@type='radio') and not(@type='hidden') "
                    "and not(@type='search')]")


def read_box(box: Locator) -> str:
    return (box.input_value() or "").strip()
