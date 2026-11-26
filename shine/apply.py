"""Apply to Shine jobs by replaying the recorded manual flow (shine/recordings/20261006-211153):

  1. open https://www.shine.com/jobs/<slug>/<company>/<jobId>
  2. click button#id_apply_<jobId> ("Apply")
  3. the page calls POST /api/v2/candidate/<candidateId>/job-apply/ {"job_id": "<jobId>", …} -> 201
     (no questions in the recorded flow)

Jobs whose button isn't a plain "Apply" are left alone (`already_applied` / `external`). Shine reposts the
same role per town (e.g. "Junior Backend Engineer (Mahbubnagar)", "(Adilabad)" …); `list` shows one
posting per company + role.

Uses the logged-in .shine-profile from `shine/record.py login`. Results go to jobs.db
(applications table + jobs.application_status / jobs.applied_at); a job is never applied to twice.

  python shine/apply.py list [N]              # top N relevant, not-yet-applied Shine jobs
  python shine/apply.py run JOB_ID [JOB_ID…]  # apply to exactly these (ids like sh-19689582)
"""
import json
import random
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
PROFILE = HERE.parent / ".shine-profile"
# Shine's login cookies are session-only, so Chrome drops them on exit; keep them here between runs.
SESSION_FILE = PROFILE / "shine_session_cookies.json"
DB_PATH = HERE.parent / "jobs.db"
MAX_PER_RUN = 5           # keep volume human-like
MAX_PER_DAY = 20
PAUSE_RANGE = (25, 60)    # seconds between applications
READ_RANGE = (4, 9)       # seconds "reading" the job page before clicking Apply

SCHEMA = """
CREATE TABLE IF NOT EXISTS applications (
    job_id     TEXT PRIMARY KEY REFERENCES jobs(id),
    status     TEXT NOT NULL,   -- applied | already_applied | screening | external | failed
    detail     TEXT,
    applied_at TEXT NOT NULL
);
"""


def connect():
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    return con


def list_candidates(n=15):
    with connect() as con:
        rows = con.execute(
            """SELECT id, match_score, title, company, experience_range, job_url FROM jobs
               WHERE site = 'shine' AND duplicate_of IS NULL AND filter_reason IS NULL
                 AND application_status IS NULL
               ORDER BY match_score DESC""").fetchall()
        done = {(c or "").lower() + "|" + re.sub(r"\s*\(.*$", "", t or "").strip().lower() for t, c in con.execute(
            "SELECT title, company FROM jobs WHERE site = 'shine' AND application_status IS NOT NULL")}
    seen, shown = set(done), 0
    for r in rows:
        key = (r[3] or "").lower() + "|" + re.sub(r"\s*\(.*$", "", r[2] or "").strip().lower()
        if key in seen:  # same role reposted for another town, or already applied
            continue
        seen.add(key)
        print(f"{r[0]:12} {r[1]:>5.0f}  {r[2][:55]:55} | {(r[3] or '')[:28]:28} | {r[4] or '':12} | {r[5]}")
        shown += 1
        if shown >= n:
            break
    if not shown:
        print("No unapplied Shine jobs in jobs.db; run scrape_jobs.py first.")


def applied_today():
    with connect() as con:
        return con.execute("SELECT COUNT(*) FROM jobs WHERE site = 'shine' AND application_status = 'applied' "
                           "AND date(applied_at) = date('now', 'localtime')").fetchone()[0]


def logged_in(page):
    """Shine's own check: /api/v2/login-check/ is 200 when logged in, 400 when not."""
    try:
        status = page.evaluate("async () => (await fetch('/api/v2/login-check/', {credentials: 'include'})).status")
    except Exception:
        return False
    return status == 200


def ensure_logged_in(ctx, page):
    """Restore saved session cookies; if still logged out, wait for the user to log in (OTP) in the window."""
    if SESSION_FILE.exists():
        try:
            ctx.add_cookies(json.loads(SESSION_FILE.read_text()))
        except Exception:
            pass
    page.goto("https://www.shine.com/", wait_until="domcontentloaded")
    page.wait_for_timeout(3000)
    if not logged_in(page):
        page.goto("https://www.shine.com/pages/myshine/login", wait_until="domcontentloaded")
        print("Not logged in to Shine: log in (phone + OTP) in the browser window; waiting up to 5 minutes…", flush=True)
        for _ in range(100):
            page.wait_for_timeout(3000)
            if "/login" not in page.url and logged_in(page):
                break
        else:
            raise SystemExit("Timed out waiting for Shine login.")
        print("  logged in", flush=True)
    save_session(ctx)


def save_session(ctx):
    """Persist the (logged-in) cookies, including session-only ones Chrome would drop on exit."""
    SESSION_FILE.write_text(json.dumps([c for c in ctx.cookies() if "shine.com" in c.get("domain", "")]))


def apply_one(page, job_id, url):
    """Returns (status, detail)."""
    code = job_id.removeprefix("sh-")
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_timeout(random.uniform(*READ_RANGE) * 1000)
    if "/login" in page.url:
        raise SystemExit("Not logged in; run `python shine/record.py login` first.")
    if "access denied" in page.title().lower():
        raise SystemExit("Shine returned Access Denied. Stopping; retry after a cool-off.")

    btn = page.locator(f"button#id_apply_{code}")
    if not btn.count() or not btn.first.is_visible():
        return "external", "no apply button for this job on the page"
    label = btn.first.inner_text().strip()
    if re.match(r"applied", label, re.I):
        return "already_applied", "button shows Applied"
    if not re.fullmatch(r"apply( now)?", label, re.I):
        return "external", f"button says {label!r}"

    try:
        with page.expect_response(lambda r: "/job-apply/" in r.url and r.request.method == "POST", timeout=20000) as info:
            btn.first.click()
    except PWTimeout:
        if "job-apply-flow" in page.url or "/login" in page.url:
            # Shine sends logged-out users here; the session expired mid-run.
            raise SystemExit("Shine logged out (job-apply-flow). Re-run; you'll be asked to log in.")
        # Not the recorded flow (e.g. a questionnaire or a redirect); leave it to a human.
        return "failed", f"no job-apply request after click; page is {page.url}"
    if info.value.status not in (200, 201):
        return "failed", f"job-apply returned {info.value.status}: {info.value.text()[:150]}"
    return "applied", f"ok ({info.value.status})"


def run(job_ids):
    if len(job_ids) > MAX_PER_RUN:
        raise SystemExit(f"At most {MAX_PER_RUN} applications per run; got {len(job_ids)}.")
    if applied_today() + len(job_ids) > MAX_PER_DAY:
        raise SystemExit(f"Daily cap: {applied_today()} Shine applications today, limit {MAX_PER_DAY}.")
    with connect() as con:
        jobs = []
        for jid in job_ids:
            row = con.execute("SELECT id, title, company, job_url FROM jobs WHERE id = ? AND site = 'shine'", (jid,)).fetchone()
            status = con.execute("SELECT application_status FROM jobs WHERE id = ?", (jid,)).fetchone()
            if not row:
                print(f"{jid}: not a Shine job in jobs.db, skipping")
            elif status and status[0] in ("applied", "already_applied"):
                print(f"{jid}: already {status[0]}, skipping")
            else:
                jobs.append(row)
    if not jobs:
        return

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            PROFILE, channel="chrome", headless=False, no_viewport=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        ensure_logged_in(ctx, page)
        for i, (jid, title, company, url) in enumerate(jobs):
            if i:
                pause = random.uniform(*PAUSE_RANGE)
                print(f"  waiting {pause:.0f}s", flush=True)
                page.wait_for_timeout(pause * 1000)
            print(f"{jid}: {title} @ {company}", flush=True)
            try:
                status, detail = apply_one(page, jid, url)
            except SystemExit:
                ctx.close()
                raise
            except Exception as e:
                status, detail = "failed", f"{type(e).__name__}: {str(e)[:200]}"
            print(f"  -> {status}: {detail}", flush=True)
            now = datetime.now().isoformat(timespec="seconds")
            with connect() as con:
                con.execute("INSERT OR REPLACE INTO applications VALUES (?, ?, ?, ?)", (jid, status, detail, now))
                con.execute("UPDATE jobs SET application_status = ?, applied_at = ? WHERE id = ?", (status, now, jid))
        if logged_in(page):
            save_session(ctx)
        ctx.close()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "list":
        list_candidates(int(sys.argv[2]) if len(sys.argv) > 2 else 15)
    elif len(sys.argv) >= 3 and sys.argv[1] == "run":
        run(sys.argv[2:])
    else:
        sys.exit(__doc__)
