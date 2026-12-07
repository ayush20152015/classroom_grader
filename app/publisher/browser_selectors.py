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


def gradebook_url(course_id: str, account_index: int = 0) -> str:
    encoded = base64.b64encode(course_id.encode()).decode().rstrip("=")
    return f"https://classroom.google.com/u/{account_index}/c/{encoded}/gb/sort-name/default"


def is_login_page(page: Page) -> bool:
    return "accounts.google.com" in page.url


def wait_for_grid(page: Page) -> Locator:
    grid = page.get_by_role("grid").first
    grid.wait_for(state="visible", timeout=30_000)
    return grid


def column_index(grid: Locator, assignment_title: str) -> int:
    """Index of the assignment's column among the header cells."""
    headers = grid.get_by_role("columnheader")
    for i in range(headers.count()):
        if assignment_title.strip().lower() in headers.nth(i).inner_text().strip().lower():
            return i
    raise LookupError(f"Assignment column '{assignment_title}' not found on the Grades page")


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
