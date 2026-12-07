"""One-time (and whenever a publish job reports needs_login):
open a real Chrome window with the saved profile and sign in to Google by hand.
The script never sees or types your password.

    python scripts/classroom_login.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from playwright.sync_api import sync_playwright  # noqa: E402

from app.config import get_settings  # noqa: E402

profile = get_settings().classroom_profile_dir
with sync_playwright() as p:
    ctx = p.chromium.launch_persistent_context(str(profile), headless=False, channel="chrome")
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto("https://classroom.google.com")
    input(f"Sign in to Google Classroom in the opened window, then press Enter here… (profile: {profile})")
    ctx.close()
print("Saved. Keep this folder private: it holds your Google session.")
