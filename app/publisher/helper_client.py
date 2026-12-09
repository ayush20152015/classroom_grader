"""Classroom Grader publisher helper: runs on the teacher's own computer.

It keeps its own Chrome profile signed in to the teacher's Google account (the
teacher signs in by hand once; this program never sees the password), asks the
Classroom Grader web app for publish jobs, types the approved grades into the
Classroom gradebook as drafts (never "Return") and reports back.

    python classroom-grader-helper.pyz setup --server https://… --key cgh_…
    python classroom-grader-helper.pyz run
    python classroom-grader-helper.pyz signin     # sign in again / switch account

Needs only Python 3.10+ and Playwright. Served by the app as a .pyz, together with
app/publisher/{browser_writer,browser_selectors,types}.py.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

HOME = Path(os.environ.get("CLASSROOM_GRADER_HELPER_HOME", Path.home() / ".classroom-grader-helper"))
CONFIG = HOME / "config.json"
PROFILE = HOME / "chrome-profile"  # holds the Google session: private to this computer
SHOTS = HOME / "screenshots"
POLL_SECONDS = 5
BUILD = "dev"  # the app writes its build id here when it serves the helper
CLASSROOM_HOME = "https://classroom.google.com/u/0/h"
SIGN_IN = "https://accounts.google.com/ServiceLogin?continue=" + CLASSROOM_HOME


def say(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# ---------- talking to the web app ----------

def load_config() -> dict:
    if not CONFIG.exists():
        sys.exit("Not set up yet: run the setup command from the Connect Claude page.")
    return json.loads(CONFIG.read_text())


def call(cfg: dict, method: str, path: str, body: dict | None = None):
    req = urllib.request.Request(
        cfg["server"].rstrip("/") + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {cfg['key']}", "Content-Type": "application/json",
                 "User-Agent": "classroom-grader-helper"},
    )
    # a free Render server can take ~a minute to wake up
    with urllib.request.urlopen(req, timeout=120) as r:
        raw = r.read()
        return r.status, (json.loads(raw) if raw else None)


def upload(cfg: dict, path: str, data: bytes) -> None:
    req = urllib.request.Request(
        cfg["server"].rstrip("/") + path, method="POST", data=data,
        headers={"Authorization": f"Bearer {cfg['key']}", "Content-Type": "application/octet-stream",
                 "User-Agent": "classroom-grader-helper"})
    with urllib.request.urlopen(req, timeout=120) as r:
        r.read()


# ---------- the browser ----------

def signed_in(url: str) -> bool:
    u = urlparse(url)
    return u.netloc == "classroom.google.com" and (u.path.startswith("/u/") or u.path.startswith("/h"))


def signed_in_quietly() -> bool:
    """Check the saved sign-in without showing a window."""
    from playwright.sync_api import sync_playwright

    from app.publisher.browser_writer import open_profile

    try:
        with sync_playwright() as p:
            ctx = open_profile(p, PROFILE, headless=True)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(CLASSROOM_HOME, wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(2500)
                return signed_in(page.url)
            finally:
                ctx.close()
    except Exception:
        return False


def ensure_signed_in(wait_minutes: int = 15, quiet_first: bool = True) -> bool:
    """Check the helper's Chrome is signed in to Google (without a window when it is);
    if it isn't, open a window and wait while the teacher signs in by hand."""
    if quiet_first and signed_in_quietly():
        return True
    from playwright.sync_api import sync_playwright

    from app.publisher.browser_writer import open_profile

    with sync_playwright() as p:
        ctx = open_profile(p, PROFILE, headless=False)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            for attempt in range(10):
                try:
                    page.goto(CLASSROOM_HOME, wait_until="domcontentloaded", timeout=60_000)
                    break
                except Exception as e:
                    say(f"Can't open Google Classroom ({str(e).splitlines()[0]}). Check the internet "
                        "connection; trying again in 30 s.")
                    page.wait_for_timeout(30_000)
            else:
                return False
            page.wait_for_timeout(2500)
            if signed_in(page.url):
                return True
            if "accounts.google.com" not in page.url:
                page.goto(SIGN_IN)
            say("Sign in to your school Google account in the Chrome window that just opened. "
                "(This helper never sees your password.)")
            deadline = time.time() + wait_minutes * 60
            while time.time() < deadline:
                page.wait_for_timeout(2000)
                if any(signed_in(pg.url) for pg in ctx.pages):
                    say("Signed in. Saved for next time.")
                    return True
            say("Timed out waiting for sign-in.")
            return False
        finally:
            ctx.close()


def handle(cfg: dict, job: dict) -> None:
    from app.publisher.browser_writer import publish_browser
    from app.publisher.types import GradeToPublish, NeedsLogin

    grades = [GradeToPublish(g["submission_id"], g["student"], g["score"]) for g in job["grades"]]
    dry = job["mode"] == "dry_run"
    title = job["assignment_title"]
    shots = SHOTS / str(job["job_id"])
    visible = cfg.get("visible", False)  # publish without a window unless Google needs one
    say(f"{'Checking' if dry else 'Writing'} {len(grades)} grade(s) for \"{title}\"…")

    def attempt(headless: bool) -> dict:
        try:
            results = [] if not grades else publish_browser(
                job["course_id"], title, grades, dry, shots,
                headless=headless, profile_dir=PROFILE, coursework_id=job["coursework_id"])
            return {"status": "done", "results": [r.as_dict() for r in results]}
        except NeedsLogin as e:
            return {"status": "needs_login", "error": str(e), "results": []}
        except Exception as e:  # report it; the teacher sees it on the Publish tab
            return {"status": "failed", "error": f"{type(e).__name__}: {e}", "results": []}

    body = attempt(headless=not visible)
    if body["status"] == "needs_login" and not visible:
        say("Google wants a sign-in: opening Chrome.")
        if ensure_signed_in(quiet_first=False):
            body = attempt(headless=True)
            if body["status"] == "needs_login":
                # Google refuses this windowless browser: publish with a window from now on
                say("Publishing with a visible Chrome window from now on.")
                cfg["visible"] = True
                CONFIG.write_text(json.dumps(cfg))
                body = attempt(headless=False)

    if body["status"] == "done":
        counts: dict[str, int] = {}
        for r in body["results"]:
            counts[r["result"]] = counts.get(r["result"], 0) + 1
        say("Done: " + (", ".join(f"{n} {k.replace('_', ' ')}" for k, n in counts.items()) or "nothing to send"))
    else:
        say(f"Failed: {body['error']}")
    # what the browser saw, when a page wasn't what the helper expected (sent before the
    # result, so the Publish tab has it when the job finishes)
    for name in ("assignment_page.png", "assignment_page.txt", "grades_page.png", "grades_page.txt"):
        f = shots / name
        if f.exists():
            try:
                upload(cfg, f"/helper/jobs/{job['job_id']}/diagnostic?name={name}", f.read_bytes())
            except Exception as e:
                say(f"Couldn't send {name} to the app ({e}); it's saved at {f}")
            f.unlink(missing_ok=True)
    call(cfg, "POST", f"/helper/jobs/{job['job_id']}/result", body)

    if body["status"] == "needs_login":
        say("Google signed this helper out.")
        ensure_signed_in(quiet_first=False)


# ---------- commands ----------

def setup(server: str, key: str) -> int:
    HOME.mkdir(parents=True, exist_ok=True)
    cfg = {"server": server.rstrip("/"), "key": key.strip()}
    try:
        _, me = call(cfg, "GET", "/helper/ping")
    except urllib.error.HTTPError as e:
        say(f"The app refused this key ({e.code}). Create a new one on the Connect Claude page.")
        return 1
    CONFIG.write_text(json.dumps(cfg))
    try:
        CONFIG.chmod(0o600)
    except OSError:
        pass
    say(f"Connected to {cfg['server']} as {me['email']}.")
    return 0 if ensure_signed_in() else 1


def run() -> int:
    cfg = load_config()
    say(f"Classroom Grader helper (version {BUILD}), connected to {cfg['server']}.")
    if not ensure_signed_in():
        return 1
    say("Waiting for grades to publish. Keep this window open; close it to stop.")
    while True:
        try:
            status, job = call(cfg, "GET", "/helper/next")
        except urllib.error.HTTPError as e:
            if e.code == 401:
                say("This helper key was replaced or removed. Run the setup command from the "
                    "Connect Claude page again.")
                return 1
            say(f"The app answered {e.code}; trying again in 30 s.")
            time.sleep(30)
            continue
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            say(f"Can't reach the app ({e}); trying again in 30 s.")
            time.sleep(30)
            continue
        if status == 204 or not job:
            time.sleep(POLL_SECONDS)
            continue
        handle(cfg, job)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="classroom-grader-helper")
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("setup")
    s.add_argument("--server", required=True)
    s.add_argument("--key", required=True)
    sub.add_parser("run")
    sub.add_parser("signin")
    a = ap.parse_args(argv)
    if a.cmd == "setup":
        return setup(a.server, a.key)
    if a.cmd == "signin":
        return 0 if ensure_signed_in() else 1
    return run()


if __name__ == "__main__":
    sys.exit(main())
