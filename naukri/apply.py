"""Apply to Naukri jobs by replaying the recorded manual flow (naukri/recordings/20261006-082527):

  1. open https://www.naukri.com/job-listings-<slug>-<jobId>
  2. click button#apply-button
  3. the page calls POST /cloudgateway-workflow/workflow-services/apply-workflow/v1/apply
     {"strJobsarr": ["<jobId>"], …}. The response either
       - says jobs[0].status 200 "You have successfully applied to this job." -> applied, or
       - carries jobs[0].questionnaire: recruiter questions asked in Naukri's chat box. Questions
         prefilled from the profile (notice period, CTC) are skipped by the chat; the rest must be
         answered before Naukri applies.
  Questionnaire jobs are answered from the shared answer bank (hirist/screening.py) in the chat
  drawer (.chatbot_Drawer): read the last bot message, type the answer into div.textArea
  [contenteditable] (or click the matching option), click .sendMsg ("Save"), repeat until the bot
  says "Thank you for your responses."; the page then re-sends the apply call with applyData and
  gets status 200. If any unprefilled mandatory question has no stored answer, nothing is typed:
  the questions are saved and the job is left as `screening` for a human.

Naukri sits behind Akamai and shows CAPTCHAs, so this drives the real page, stops on any challenge,
and caps volume well below Naukri's own 50/day quota.

  python naukri/apply.py list [N]              # top N relevant, not-yet-applied Naukri jobs
  python naukri/apply.py run JOB_ID [JOB_ID…]  # apply to exactly these (ids like nk-240926029552)
"""
import difflib
import random
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "hirist"))
import screening  # noqa: E402  (shared answer bank / question tables)

PROFILE = HERE.parent / ".naukri-profile"
DB_PATH = HERE.parent / "jobs.db"
APPLY_API = "/apply-workflow/v1/apply"
MAX_PER_RUN = 5           # keep volume human-like
MAX_PER_DAY = 15          # our own cap; Naukri's quota is 50/day
PAUSE_RANGE = (90, 180)   # seconds between applications; slower since Naukri started showing CAPTCHAs
READ_RANGE = (5, 10)      # seconds "reading" the job page before clicking Apply

# Naukri question types / categories -> the shared screening tables' qtype / identifier
QTYPES = {"Text Box": 4, "Text Area": 5, "List Menu": 2, "Radio Button": 2, "Check Box": 2}
CATEGORIES = {"NOTICE_PERIOD_AUTO_SUGGESTED": "notice_period", "JPSQ_20043": "current_salary",
              "JPSQ_20083": "expected_salary"}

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


def applied_today():
    with connect() as con:
        return con.execute("SELECT COUNT(*) FROM jobs WHERE site = 'naukri' AND application_status = 'applied' "
                           "AND date(applied_at) = date('now', 'localtime')").fetchone()[0]


def list_candidates(n=15):
    with connect() as con:
        rows = con.execute(
            """SELECT id, match_score, title, company, experience_range, job_url FROM jobs
               WHERE site = 'naukri' AND duplicate_of IS NULL AND filter_reason IS NULL
                 AND application_status IS NULL
               ORDER BY match_score DESC, date_posted DESC LIMIT ?""", (n,)).fetchall()
    for r in rows:
        print(f"{r[0]:17} {r[1]:>5.0f}  {r[2][:55]:55} | {(r[3] or '')[:26]:26} | {r[4] or '':9} | {r[5]}")
    if not rows:
        print("No unapplied Naukri jobs in jobs.db; run scrape_jobs.py first.")


def save_questionnaire(job_id, questionnaire):
    """Store Naukri recruiter questions in the shared screening tables. Returns the unprefilled mandatory ones."""
    questions = [{
        "question_id": str(q["questionId"]), "question": q["questionName"].strip(),
        "qtype": QTYPES.get(q.get("questionType"), 4),
        "options": list((q.get("answerOption") or {}).values()) or None,
        "mandatory": bool(q.get("isMandatory")), "identifier": CATEGORIES.get(q.get("category")),
    } for q in questionnaire]
    with screening.connect() as con:
        screening.save_questions(con, job_id, questions)
    prefilled = {str(q["questionId"]) for q in questionnaire if q.get("prefillData")}
    return [q["question"] for q in questions if q["mandatory"] and q["question_id"] not in prefilled]


DRAWER = ".chatbot_Drawer"


def _bot_messages(page):
    return [t.strip() for t in page.locator(f"{DRAWER} li.botItem .botMsg").all_inner_texts() if t.strip()]


def answer_chat(page, job_id, questionnaire, apply_responses):
    """Answer Naukri's recruiter chat from the answer bank. Returns (status, detail)."""
    prefilled = {str(q["questionId"]) for q in questionnaire if q.get("prefillData")}
    by_text = {" ".join(q["questionName"].split()).lower(): q for q in questionnaire}
    with screening.connect() as con:
        def answer_for(text):
            key = " ".join(text.split()).lower()
            match = difflib.get_close_matches(key, list(by_text), n=1, cutoff=0.6)
            q = by_text[match[0]] if match else None
            return screening.resolve(con, {
                "question": q["questionName"] if q else text, "identifier": CATEGORIES.get(q.get("category")) if q else None,
                "qtype": QTYPES.get(q.get("questionType"), 4) if q else 4,
                "options": list((q.get("answerOption") or {}).values()) or None if q else None})

        missing = [q["questionName"] for q in questionnaire
                   if q.get("isMandatory") and str(q["questionId"]) not in prefilled and answer_for(q["questionName"]) is None]
    if missing:
        return "screening", f"{len(missing)} unanswered: " + " | ".join(" ".join(m.split())[:60] for m in missing)

    page.wait_for_selector(f"{DRAWER} li.botItem", timeout=15000)
    answered = 0
    for _ in range(len(questionnaire) + 3):
        page.wait_for_timeout(random.uniform(1.5, 3.0) * 1000)
        msgs = _bot_messages(page)
        if not msgs or re.search(r"thank you for your responses", msgs[-1], re.I) or not page.locator(DRAWER).is_visible():
            break
        with screening.connect() as con:
            a = None
            key = " ".join(msgs[-1].split()).lower()
            match = difflib.get_close_matches(key, list(by_text), n=1, cutoff=0.6)
            q = by_text[match[0]] if match else None
            a = screening.resolve(con, {
                "question": q["questionName"] if q else msgs[-1], "identifier": CATEGORIES.get(q.get("category")) if q else None,
                "qtype": QTYPES.get(q.get("questionType"), 4) if q else 4,
                "options": list((q.get("answerOption") or {}).values()) or None if q else None})
        if a is None:
            return "screening", f"chat asked an unknown question: {msgs[-1][:80]}"
        n_before = len(msgs)
        # "How many years…" chat inputs take a number only; a saved "2.6 years" answer left Save disabled.
        lead = re.match(r"\s*(\d+(?:\.\d+)?)\b", a.get("text") or "")
        if lead and "option" not in a and re.search(r"\bhow many years\b|\byears of\b", msgs[-1], re.I):
            a = {"text": lead.group(1)}
        chip_text = a.get("option") or a.get("text")
        chip = page.locator(DRAWER).get_by_text((chip_text or "").strip(), exact=True)
        # A bare number ("0") also matches unrelated drawer text, and clicking that sent nothing (the chat
        # stalled after every "0 years" answer), so plain numbers are always typed.
        numeric = bool(re.fullmatch(r"\d+(\.\d+)?", (chip_text or "").strip()))
        if "option" in a or (chip_text and not numeric and chip.count()):  # click a matching option chip when one is shown
            chip.last.click()
        else:
            box = page.locator(f"{DRAWER} div.textArea[contenteditable='true']").last
            box.click()
            page.keyboard.type(a["text"] if "text" in a else f"{a['number']:g}", delay=random.randint(40, 90))
        page.wait_for_timeout(600)
        # Save is disabled (div.send.disabled) when the chip click already submitted, or for multi-select
        # chips until one is picked; only click it when it's enabled.
        send_wrap = page.locator(f"{DRAWER} .send").last
        if send_wrap.count() and send_wrap.is_visible() and "disabled" not in (send_wrap.get_attribute("class") or ""):
            send_wrap.locator(".sendMsg").click(timeout=5000)
        answered += 1
        try:  # wait for the bot's next message (or the drawer closing)
            page.wait_for_function(
                f"n => document.querySelectorAll('{DRAWER} li.botItem .botMsg').length > n"
                f" || !document.querySelector('{DRAWER}')", arg=n_before, timeout=15000)
        except PWTimeout:
            # Keep the drawer's markup so the stall can be diagnosed (e.g. a "Yes" chip click that sent nothing).
            dump = HERE / "recordings" / "chat" / f"stall-{job_id}.html"
            dump.write_text(page.locator(DRAWER).inner_html())
            return "failed", f"chat didn't move on after answering: {msgs[-1][:80]} (drawer saved to {dump.name})"

    for _ in range(10):  # the page re-sends apply with applyData once the chat closes
        done = [r for r in apply_responses[1:] if (r.get("jobs") or [{}])[0].get("status") == 200]
        # The confirmation URL carries Naukri's per-job result, e.g. multiApplyResp={"<jobId>":200};
        # it's the fallback when the page navigated before the response body could be read.
        confirmed = "/myapply/saveApply" in page.url and re.search(r"multiApplyResp=%7B%22\d+%22%3A200%7D", page.url)
        if done or confirmed:
            return "applied", f"ok, answered {answered} recruiter question(s) in chat"
        page.wait_for_timeout(1500)
    return "failed", f"answered {answered} chat question(s) but no successful apply response; page is {page.url}"


def blocked(page):
    title = page.title().lower()
    return "access denied" in title or bool(page.locator("iframe[src*='captcha'], #captcha, .captcha").filter(visible=True).count()) \
        or "check the box to let us know you" in page.inner_text("body")[:2000].lower()


def apply_one(page, job_id, url):
    """Returns (status, detail)."""
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_timeout(random.uniform(*READ_RANGE) * 1000)
    if blocked(page):
        print("    Naukri is showing a CAPTCHA: solve it in the browser window (waiting up to 3 minutes)…", flush=True)
        for _ in range(60):
            page.wait_for_timeout(3000)
            if not blocked(page):
                break
        else:
            raise SystemExit("CAPTCHA not solved within 3 minutes. Stopping.")
        page.goto(url, wait_until="domcontentloaded")  # reload the job page after the challenge
        page.wait_for_timeout(random.uniform(*READ_RANGE) * 1000)
        if blocked(page):
            raise SystemExit("Naukri is still showing a CAPTCHA / Access Denied after solving. Stopping.")
    if "/nlogin" in page.url:
        raise SystemExit("Not logged in; run `python naukri/record.py login` first.")

    if page.locator("#already-applied, button:has-text('Applied')").filter(visible=True).count():
        return "already_applied", "page shows Applied"
    btn = page.locator("button#apply-button")
    if not btn.count() or not btn.first.is_visible():
        site_btn = page.locator("#company-site-button, button:has-text('Apply on company site')").filter(visible=True)
        return "external", "apply on company site" if site_btn.count() else "no apply button on the job page"

    apply_responses = []

    def on_resp(r):
        if APPLY_API in r.url and r.request.method == "POST":
            try:
                apply_responses.append(r.json())
            except Exception:
                pass
    page.on("response", on_resp)
    try:
        with page.expect_response(lambda r: APPLY_API in r.url and r.request.method == "POST", timeout=20000) as info:
            btn.first.click()
        data = info.value.json()
    except PWTimeout:
        page.remove_listener("response", on_resp)
        return "failed", f"no apply request after click; page is {page.url}"
    except Exception as e:
        # The page can navigate to /myapply/saveApply before the body is read ("No resource with given
        # identifier"); that navigation only happens after a successful apply.
        page.remove_listener("response", on_resp)
        page.wait_for_timeout(2000)
        if "/myapply/saveApply" in page.url:
            return "applied", "ok (page moved to the apply confirmation)"
        return "failed", f"couldn't read apply response ({type(e).__name__}); page is {page.url}"

    job = (data.get("jobs") or [{}])[0]
    quota = data.get("quotaDetails") or {}
    if quota:
        print(f"    Naukri quota: {quota.get('dailyApplied')}/{quota.get('dailyQuota')} today", flush=True)
    if job.get("questionnaire"):
        save_questionnaire(job_id, job["questionnaire"])
        try:
            return answer_chat(page, job_id, job["questionnaire"], apply_responses)
        except Exception as e:
            # After the last answer the page re-applies and navigates to /myapply/saveApply, which can
            # interrupt reading the chat. Success is decided by Naukri's response, not by the chat.
            page.wait_for_timeout(3000)
            if any((r.get("jobs") or [{}])[0].get("status") == 200 for r in apply_responses[1:]) \
                    or "/myapply/saveApply" in page.url:
                return "applied", "ok, chat completed (page navigated to the apply confirmation)"
            try:  # last resort: ask the job page itself
                page.goto(url, wait_until="domcontentloaded")
                page.wait_for_timeout(5000)
                if page.locator("#already-applied").count():
                    return "applied", "ok, chat completed (job page shows Applied)"
            except Exception:
                pass
            return "failed", f"{type(e).__name__} during chat: {str(e)[:150]}"
        finally:
            page.remove_listener("response", on_resp)
    page.remove_listener("response", on_resp)
    if job.get("status") == 200:
        return "applied", job.get("message", "ok")
    return "failed", f"apply response: {str(job)[:200]}"


def run(job_ids):
    if len(job_ids) > MAX_PER_RUN:
        raise SystemExit(f"At most {MAX_PER_RUN} applications per run; got {len(job_ids)}.")
    if applied_today() + len(job_ids) > MAX_PER_DAY:
        raise SystemExit(f"Daily cap: {applied_today()} Naukri applications today, limit {MAX_PER_DAY}.")
    with connect() as con:
        jobs = []
        for jid in job_ids:
            row = con.execute("SELECT id, title, company, job_url FROM jobs WHERE id = ? AND site = 'naukri'", (jid,)).fetchone()
            status = con.execute("SELECT application_status FROM jobs WHERE id = ?", (jid,)).fetchone()
            if not row:
                print(f"{jid}: not a Naukri job in jobs.db, skipping")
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
