"""Apply to Foundit "Quick Apply" jobs by replaying the recorded manual flow
(foundit/recordings/20261005-145335):

  1. open https://www.foundit.in/job/<slug>-<jobId>
  2. click the main job's #applyJobJD button#applyBtn ("Quick Apply"); similar-job cards reuse the id
  3. the page calls GET /job-detail/api/canJobApply?jobId=<jobId> and either lands on
     /srp/applied-success?id=<jobId> or stays on the job page showing "Applied …"
  4. success is confirmed with POST /job-detail/api/userJobInfo ["<jobId>"] -> applied: true

Foundit sits behind Akamai bot protection, so this drives the real page instead of calling the API.
Jobs whose button isn't "Quick Apply" (company-site redirects) are marked `external`. The optional
"personal questions" offered after applying come with AI-written answers; they are never submitted.

Uses the logged-in .foundit-profile from `foundit/record.py login`. Results go to jobs.db
(applications table + jobs.application_status / jobs.applied_at); a job is never applied to twice.

  python foundit/apply.py list [N]              # top N relevant, not-yet-applied Foundit jobs
  python foundit/apply.py run JOB_ID [JOB_ID…]  # apply to exactly these (ids like fi-34907163)
"""
import random
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
PROFILE = HERE.parent / ".foundit-profile"
DB_PATH = HERE.parent / "jobs.db"
MAX_PER_RUN = 5           # keep volume human-like
# Foundit's Akamai protection blocked the browser after ~30 applications in one day; stay well below that.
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
               WHERE site = 'foundit' AND duplicate_of IS NULL AND filter_reason IS NULL
                 AND application_status IS NULL
                 AND listing_type = 'quick_apply'
               ORDER BY match_score DESC LIMIT ?""", (n,)).fetchall()
    for r in rows:
        print(f"{r[0]:12} {r[1]:>5.0f}  {r[2][:60]:60} | {(r[3] or '')[:28]:28} | {r[4] or '':10} | {r[5]}")
    if not rows:
        print("No unapplied Foundit jobs in jobs.db; run scrape_jobs.py first.")


def applied_on_foundit(page, code):
    """Foundit's own record of whether this job is applied (True/False), or None if unknown."""
    try:
        info = page.evaluate(
            """async id => (await (await fetch('/job-detail/api/userJobInfo', {method: 'POST',
                 headers: {'content-type': 'application/json'}, body: JSON.stringify([id])})).json())""", code)
        return bool(info[0]["applied"]) if info else None
    except Exception:
        return None


def apply_one(page, job_id, url):
    """Returns (status, detail)."""
    code = job_id.removeprefix("fi-")
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_timeout(random.uniform(*READ_RANGE) * 1000)
    if re.search(r"/(login|rio/login)", page.url):
        raise SystemExit("Not logged in; run `python foundit/record.py login` first.")
    if "access denied" in page.title().lower():
        # Akamai bot protection has blocked this browser/IP; every further page would fail too.
        raise SystemExit("Foundit returned Access Denied (bot protection). Stopping; retry after a cool-off.")
    if applied_on_foundit(page, code):
        return "already_applied", "Foundit reports applied"

    # id="applyBtn" is reused by a hidden sticky-header copy and by "personalized job" cards for OTHER
    # jobs; the main job's button is the one inside #applyJobJD. Never fall back to another #applyBtn:
    # that would apply to a different job.
    btn = page.locator("#applyJobJD button#applyBtn")
    if not btn.count() or not btn.first.is_visible():
        return "external", "no main apply button on the job page"
    label = btn.first.inner_text().strip()
    if not re.fullmatch(r"quick apply", label, re.I):
        return "external", f"button says {label!r} (not Quick Apply)"

    btn.first.click()
    # Success = Foundit's own applied flag. The page sometimes lands on /srp/applied-success and
    # sometimes stays on the job page showing "Applied …", so neither URL is a reliable signal.
    for _ in range(10):
        page.wait_for_timeout(2000)
        if applied_on_foundit(page, code):
            where = "applied-success page" if "/srp/applied-success" in page.url else "stayed on job page"
            return "applied", f"ok ({where})"
    # Not the recorded flow (e.g. a questionnaire or a redirect); leave it to a human.
    return "failed", f"Foundit doesn't report applied 20s after clicking; page is {page.url}"


def run(job_ids):
    if len(job_ids) > MAX_PER_RUN:
        raise SystemExit(f"At most {MAX_PER_RUN} applications per run; got {len(job_ids)}.")
    with connect() as con:
        jobs = []
        for jid in job_ids:
            row = con.execute("SELECT id, title, company, job_url FROM jobs WHERE id = ? AND site = 'foundit'", (jid,)).fetchone()
            status = con.execute("SELECT application_status FROM jobs WHERE id = ?", (jid,)).fetchone()
            if not row:
                print(f"{jid}: not a Foundit job in jobs.db, skipping")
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
        ctx.close()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "list":
        list_candidates(int(sys.argv[2]) if len(sys.argv) > 2 else 15)
    elif len(sys.argv) >= 3 and sys.argv[1] == "run":
        run(sys.argv[2:])
    else:
        sys.exit(__doc__)
