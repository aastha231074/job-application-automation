"""Apply to Instahyre jobs by replaying the recorded manual flow (instahyre/recordings/20261010-193009):

  1. open https://www.instahyre.com/job-<jobId>-<slug>/
  2. click "Apply now" (.apply-button button)
  3. the page calls POST /api/v1/candidate_opportunities/candidate_matching/apply
     {"job_id": <jobId>, "is_interested": true, …} -> {"success": true, "message": "Successfully stored interest…"}
     (no questions in the recorded flow)

Uses the logged-in .instahyre-profile from `instahyre/record.py login`. Results go to jobs.db
(applications table + jobs.application_status / jobs.applied_at); a job is never applied to twice.

  python instahyre/apply.py list [N]              # top N relevant, not-yet-applied Instahyre jobs
  python instahyre/apply.py run JOB_ID [JOB_ID…]  # apply to exactly these (ids like ih-442741)
"""
import random
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
PROFILE = HERE.parent / ".instahyre-profile"
DB_PATH = HERE.parent / "jobs.db"
MAX_PER_RUN = 5           # keep volume human-like
MAX_PER_DAY = 60          # raised at the user's request (was 20)
PAUSE_RANGE = (25, 60)    # seconds between applications
READ_RANGE = (4, 9)       # seconds "reading" the job page before clicking Apply

SCHEMA = """
CREATE TABLE IF NOT EXISTS applications (
    job_id     TEXT PRIMARY KEY REFERENCES jobs(id),
    status     TEXT NOT NULL,   -- applied | already_applied | screening | external | closed | failed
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
               WHERE site = 'instahyre' AND duplicate_of IS NULL AND filter_reason IS NULL
                 AND application_status IS NULL
               ORDER BY match_score DESC LIMIT ?""", (n,)).fetchall()
    for r in rows:
        print(f"{r[0]:12} {r[1]:>5.0f}  {r[2][:60]:60} | {(r[3] or '')[:28]:28} | {r[4] or '':10} | {r[5]}")
    if not rows:
        print("No unapplied Instahyre jobs in jobs.db; run scrape_jobs.py first.")


def applied_today():
    with connect() as con:
        return con.execute("SELECT COUNT(*) FROM jobs WHERE site = 'instahyre' AND application_status = 'applied' "
                           "AND date(applied_at) = date('now', 'localtime')").fetchone()[0]


def apply_one(page, job_id, url):
    """Returns (status, detail)."""
    code = job_id.removeprefix("ih-")
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_timeout(random.uniform(*READ_RANGE) * 1000)
    if "/login" in page.url:
        raise SystemExit("Not logged in; run `python instahyre/record.py login` first.")
    if "access denied" in page.title().lower():
        raise SystemExit("Instahyre returned Access Denied. Stopping; retry after a cool-off.")
    if "/conflicting_accounts" in page.url:
        # Instahyre wants the user to confirm phone ownership (which disables other accounts): a human decision.
        raise SystemExit("Instahyre shows 'Conflicting accounts' for your phone number; resolve it in the browser first.")

    if page.get_by_text("no longer accepting applications").count():
        return "closed", "job is no longer accepting applications"
    btn = page.locator(".apply-button button").filter(visible=True)
    if not btn.count():
        done = page.get_by_text(re.compile(r"^\s*(applied|interest (sent|shown))\s*$", re.I)).filter(visible=True)
        return ("already_applied", "page shows Applied") if done.count() else ("external", "no Apply button on the job page")
    label = btn.first.inner_text().strip()
    if re.match(r"applied", label, re.I):
        return "already_applied", "button shows Applied"
    if not re.fullmatch(r"apply( now)?|i'?m interested", label, re.I):
        return "external", f"button says {label!r}"

    try:
        # Instahyre's own listings POST to candidate_matching/apply; jobs it sourced from elsewhere
        # ("external_jobs") POST to external_jobs/sourced_job_apply/apply instead.
        with page.expect_response(lambda r: r.request.method == "POST" and (
                "/candidate_matching/apply" in r.url or "/sourced_job_apply/apply" in r.url), timeout=20000) as info:
            # The button is disabled until the job data loads (ng-disabled="!jobDataLoaded"), and its
            # wrapping <a> intercepts pointer clicks, so fire the click on the button itself.
            page.wait_for_function("b => !b.disabled", arg=btn.first.element_handle(), timeout=15000)
            btn.first.dispatch_event("click")
        data = info.value.json()
    except PWTimeout:
        # Not the recorded flow (e.g. a questionnaire or a redirect); leave it to a human.
        return "failed", f"no apply request after click; page is {page.url}"
    except Exception as e:
        return "failed", f"couldn't read apply response ({type(e).__name__})"
    if data.get("success"):
        return "applied", data.get("message", "ok")
    page.wait_for_timeout(2000)
    if info.value.ok and re.match(r"applied", btn.first.inner_text().strip(), re.I):
        return "applied", f"button shows Applied ({info.value.url.split('/api/v1/')[-1]})"
    return "failed", f"apply response: {str(data)[:200]}"


def run(job_ids):
    if len(job_ids) > MAX_PER_RUN:
        raise SystemExit(f"At most {MAX_PER_RUN} applications per run; got {len(job_ids)}.")
    if applied_today() + len(job_ids) > MAX_PER_DAY:
        raise SystemExit(f"Daily cap: {applied_today()} Instahyre applications today, limit {MAX_PER_DAY}.")
    with connect() as con:
        jobs = []
        for jid in job_ids:
            row = con.execute("SELECT id, title, company, job_url FROM jobs WHERE id = ? AND site = 'instahyre'", (jid,)).fetchone()
            status = con.execute("SELECT application_status FROM jobs WHERE id = ?", (jid,)).fetchone()
            if not row:
                print(f"{jid}: not an Instahyre job in jobs.db, skipping")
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
