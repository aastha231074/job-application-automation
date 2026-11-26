"""Apply to Hirist jobs by replaying the recorded manual flow (hirist/recordings/20261004-070443):

  1. open https://www.hirist.tech/j/<slug>-<jobId>
  2. click the "Apply" button
  3. the page calls POST gladiator.hirist.tech/job/apply?jobcode=<jobId> {"coverLetter":0}
     and navigates to /job/applied?jobId=<jobId>
  …or, for jobs with a screening form (recorded in hirist/recordings/20261005-092157):
  3. the page goes to /job/<jobId>/screening; its questions come from assessmentapi /v1/questionnaire
  4. each answer is filled from the answer bank (screening.py), then "Next" submits:
     POST assessmentapi/v1/questionResponse + POST gladiator/job/assessment_complete -> /job/applied
     If any mandatory question has no stored answer, nothing is submitted: the questions are saved,
     the job stays `screening`, and `screening.py unanswered` lists what to answer.

Uses the logged-in .hirist-profile from `record.py login`. Applications are logged in jobs.db
(table applications, mirrored in jobs.application_status / jobs.applied_at),
and a job is never applied to twice.

  python hirist/apply.py list [N]              # top N relevant, not-yet-applied Hirist jobs from jobs.db
  python hirist/apply.py run JOB_ID [JOB_ID…]  # apply to exactly these (ids like hr-1675329)
"""
import random
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

import screening

HERE = Path(__file__).resolve().parent
PROFILE = HERE.parent / ".hirist-profile"
DB_PATH = HERE.parent / "jobs.db"
MAX_PER_RUN = 5           # keep volume human-like
PAUSE_RANGE = (25, 60)    # seconds between applications
READ_RANGE = (4, 9)       # seconds "reading" the job page before clicking Apply
FIELD_RANGE = (0.6, 1.8)  # seconds between filling screening fields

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


def con_value(sql, *params):
    with connect() as con:
        row = con.execute(sql, params).fetchone()
    return row[0] if row else None


def list_candidates(n=15):
    with connect() as con:
        rows = con.execute(
            """SELECT j.id, j.match_score, j.title, j.company, j.experience_range, j.job_url
               FROM jobs j LEFT JOIN applications a ON a.job_id = j.id
               WHERE j.site = 'hirist' AND j.duplicate_of IS NULL AND j.filter_reason IS NULL
                 AND a.job_id IS NULL AND j.application_status IS NULL
               ORDER BY j.match_score DESC LIMIT ?""", (n,)).fetchall()
    for r in rows:
        print(f"{r[0]:12} {r[1]:>5.0f}  {r[2][:60]:60} | {(r[3] or '')[:28]:28} | {r[4] or '':10} | {r[5]}")
    if not rows:
        print("No unapplied Hirist jobs in jobs.db; run scrape_jobs.py first.")


def fill_screening(page, job_id, code, payload=None):
    """Answer the screening form from the bank and submit it. Returns (status, detail)."""
    if payload is None:
        with page.expect_response(lambda r: screening.QUESTIONNAIRE_API in r.url, timeout=20000) as info:
            page.goto(f"https://www.hirist.tech/job/{code}/screening", wait_until="domcontentloaded")
        payload = info.value.json()
    questions = screening.parse_questionnaire(payload)
    with screening.connect() as con:
        screening.save_questions(con, job_id, questions)
        answers = [screening.resolve(con, q) for q in questions]
    missing = [q["question"] for q, a in zip(questions, answers) if a is None and q["mandatory"]]
    if missing:
        return "screening", f"{len(missing)} unanswered: " + " | ".join(" ".join(m.split())[:60] for m in missing)

    # Wait for the first question's own container; a generic "textarea, input" wait can latch onto the
    # header's hidden search box and time out.
    first = questions[0]["question_id"]
    page.locator(f"[id='question-{first}'], [id='{first}']").first.wait_for(state="visible", timeout=20000)
    page.wait_for_timeout(random.uniform(*READ_RANGE) * 1000)
    for q, a in zip(questions, answers):
        if a is None:  # optional question we have no answer for
            continue
        qid = q["question_id"]
        box = page.locator(f"[id='question-{qid}'], [id='{qid}']").first
        if "text" in a:
            box.locator("textarea, input[type=text]").first.fill(a["text"])
        elif "number" in a:
            box.locator("input[type=number]").first.fill(f"{a['number']:g}")
        else:
            option = a["option"].strip()
            target = box.locator("button.pill-option, label").filter(
                has_text=re.compile(rf"^\s*{re.escape(option)}\s*$", re.I)).first
            if not target.count():  # radio inputs sit outside the container in some layouts
                target = page.locator(f"label[for^='{qid}-op']").filter(
                    has_text=re.compile(rf"^\s*{re.escape(option)}\s*$", re.I)).first
            target.click()
        page.wait_for_timeout(random.uniform(*FIELD_RANGE) * 1000)

    submit = page.get_by_role("button", name=re.compile(r"^\s*(next|submit)\s*$", re.I)).first
    try:
        with page.expect_response(lambda r: r.url.endswith("/v1/questionResponse") and r.request.method == "POST",
                                  timeout=20000) as info:
            submit.click()
    except PWTimeout:
        return "screening", f"form not submitted (validation?); page is {page.url}"
    if info.value.status != 200:
        return "failed", f"questionResponse returned {info.value.status}"
    try:
        page.wait_for_url(re.compile(rf"/job/applied\?jobId={code}"), timeout=15000)
    except PWTimeout:
        return "applied", f"screening submitted but stayed on {page.url}"
    return "applied", f"ok, screening answered ({sum(a is not None for a in answers)}/{len(questions)})"


def apply_one(page, job_id, url, resume_screening=False):
    """Returns (status, detail)."""
    code = job_id.removeprefix("hr-")
    if resume_screening:  # Apply was already clicked on an earlier run; only the form is left
        return fill_screening(page, job_id, code)
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_timeout(random.uniform(*READ_RANGE) * 1000)
    if "/login" in page.url:
        raise SystemExit("Not logged in; run `python hirist/record.py login` first.")

    buttons = page.get_by_role("button", name=re.compile(r"^\s*(apply|applied)\b", re.I))
    labels = [b.inner_text().strip() for b in buttons.all() if b.is_visible()]
    if any(l.lower().startswith("applied") for l in labels):
        return "already_applied", "button shows Applied"
    apply_btn = page.get_by_role("button", name=re.compile(r"^\s*apply\s*$", re.I))
    if not apply_btn.count():
        return "external", f"no plain Apply button (saw {labels or 'none'})"

    questionnaires = []
    on_resp = lambda r: questionnaires.append(r) if screening.QUESTIONNAIRE_API in r.url else None
    page.on("response", on_resp)
    try:
        with page.expect_response(lambda r: f"/job/apply?jobcode={code}" in r.url, timeout=20000) as resp_info:
            apply_btn.first.click()
        resp = resp_info.value
    except PWTimeout:
        if "/job/applied" in page.url:  # reposted jobs land on the applied page under a newer job id
            return "applied", f"ok (landed on {page.url.split('hirist.tech')[-1]})"
        if "/screening" in page.url:
            page.wait_for_timeout(3000)  # let the questionnaire load
            payload = questionnaires[-1].json() if questionnaires else None
            return fill_screening(page, job_id, code, payload)
        return "failed", f"no apply request after click; page is {page.url}"
    finally:
        page.remove_listener("response", on_resp)
    if resp.status != 200:
        return "failed", f"apply API returned {resp.status}"
    try:
        page.wait_for_url(re.compile(rf"/job/applied\?jobId={code}"), timeout=10000)
    except PWTimeout:
        return "applied", f"API 200 but stayed on {page.url}"
    return "applied", "ok"


def run(job_ids):
    if len(job_ids) > MAX_PER_RUN:
        raise SystemExit(f"At most {MAX_PER_RUN} applications per run; got {len(job_ids)}.")
    with connect() as con:
        jobs = []
        for jid in job_ids:
            row = con.execute("SELECT id, title, company, job_url, application_status = 'screening' "
                              "FROM jobs WHERE id = ? AND site = 'hirist'", (jid,)).fetchone()
            done = con.execute("SELECT status, applied_at FROM applications WHERE job_id = ?", (jid,)).fetchone()
            if not row:
                print(f"{jid}: not a Hirist job in jobs.db, skipping")
            elif done and done[0] in ("applied", "already_applied"):
                print(f"{jid}: already {done[0]} at {done[1]}, skipping")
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
        for i, (jid, title, company, url, resume_screening) in enumerate(jobs):
            if i:
                pause = random.uniform(*PAUSE_RANGE)
                print(f"  waiting {pause:.0f}s", flush=True)
                page.wait_for_timeout(pause * 1000)
            print(f"{jid}: {title} @ {company}", flush=True)
            try:
                status, detail = apply_one(page, jid, url, bool(resume_screening))
            except SystemExit:
                ctx.close()
                raise
            except Exception as e:
                status, detail = "failed", f"{type(e).__name__}: {str(e)[:200]}"
            print(f"  -> {status}: {detail}", flush=True)
            now = datetime.now().isoformat(timespec="seconds")
            if status == "already_applied":  # keep the original timestamp if we have one
                now = con_value("SELECT applied_at FROM jobs WHERE id = ?", jid) or now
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
