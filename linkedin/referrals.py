"""Ask existing LinkedIn connections (1st-degree only) for referrals to jobs in jobs.db.

Connections come from LinkedIn's own data export (Settings → Data privacy → Get a copy of your data),
not from scraping. messages.csv in the same export is read only for who you've talked to and when
(never message content), so people you messaged recently are skipped and people you've talked to rank higher.
Nothing is sent without review:

  python linkedin/referrals.py import EXPORT_DIR      # load Connections.csv (+ messages.csv dates) into jobs.db
  python linkedin/referrals.py matches [N]            # companies with both a relevant job and connections there
  python linkedin/referrals.py draft [N]              # write up to N new referral drafts (default 10)
  python linkedin/referrals.py recruiters [N]         # write up to N drafts to recruiter/HR connections asking about
                                                      # openings, with the resume attached (default 15)
  python linkedin/referrals.py show [all]             # drafts awaiting review (or every row)
  python linkedin/referrals.py approve ID [ID…]       # mark ready to send ("approve all" for every draft)
  python linkedin/referrals.py skip ID [ID…]          # never send these
  python linkedin/referrals.py edit ID                # open the draft in $EDITOR
  python linkedin/referrals.py send [N] [--dry]       # send up to N approved (daily cap MAX_PER_DAY);
                                                      # --dry types the message but stops before Send
  python recorder.py linkedin login                   # one-time: log in to LinkedIn in the script's Chrome profile

Rules: 1st-degree connections only (the profile must show "1st" and a Message button; no connection requests,
no InMail); at most PER_COMPANY people per company and one message per person per RECONTACT_DAYS;
nothing sent unless approved; MAX_PER_DAY sends (referrals and recruiter notes together) with long random pauses;
stops on any LinkedIn checkpoint; never sends if the job link / message is already in the thread, and never sends a
recruiter note unless the resume shows as attached.
"""
import csv
import os
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import personal as me  # noqa: E402  (profile.json: name, pitch, hooks)
DB_PATH = HERE.parent / "jobs.db"
ME_URL = me.LINKEDIN_PATH
MAX_PER_DAY = 10
PAUSE_RANGE = (60, 180)     # seconds between sends
TYPE_DELAY = (25, 70)       # ms per keystroke
RECONTACT_DAYS = 60
PER_COMPANY = 2             # people asked per company
JOB_MAX_AGE_DAYS = 21
MAX_MIN_YEARS = 4           # skip listings asking for more than this
MIN_MATCH_SCORE = 15        # jobs.match_score below this aren't worth a referral ask
RESUME = me.RESUME
RECRUITER = re.compile(r"recruit|talent|hiring|\bhr\b|hrbp|human resource|people partner|staffing", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS li_connections (
    url            TEXT PRIMARY KEY,
    first_name     TEXT,
    last_name      TEXT,
    company        TEXT,
    position       TEXT,
    connected_on   TEXT,
    company_key    TEXT,      -- normalized company name, matched against normalized jobs.company
    last_messaged  TEXT,      -- last message either way (from messages.csv), NULL = never
    warm           INTEGER    -- 1 if you've exchanged messages before
);
CREATE INDEX IF NOT EXISTS idx_li_conn_company ON li_connections(company_key);
CREATE TABLE IF NOT EXISTS li_outreach (
    id         INTEGER PRIMARY KEY,
    conn_url   TEXT NOT NULL REFERENCES li_connections(url),
    job_id     TEXT NOT NULL REFERENCES jobs(id),
    body       TEXT NOT NULL,
    status     TEXT NOT NULL,     -- draft | approved | sent | skipped | failed
    created_at TEXT NOT NULL,
    sent_at    TEXT,
    detail     TEXT,
    UNIQUE (conn_url, job_id)
);
"""

SUFFIX = re.compile(r"\b(private|pvt|limited|ltd|inc|llc|llp|plc|corp|corporation|co|company|technologies|technology|"
                    r"solutions|services|india|global|group|international|the)\b")


def company_key(name):
    s = (name or "").lower().replace(".com", " ")
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"[^a-z0-9& ]", " ", s)
    return " ".join(SUFFIX.sub(" ", s).split())


# Added after the first version: what kind of note it is, and whether the resume goes with it.
# Recruiter notes with no matching job at the company have job_id = ''.
LATER_COLUMNS = {"kind": "TEXT NOT NULL DEFAULT 'referral'", "attach_resume": "INTEGER NOT NULL DEFAULT 0"}


def connect():
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    have = {r[1] for r in con.execute("PRAGMA table_info(li_outreach)")}
    for col, decl in LATER_COLUMNS.items():
        if col not in have:
            con.execute(f"ALTER TABLE li_outreach ADD COLUMN {col} {decl}")
    return con


# --- import -------------------------------------------------------------------------------------------------

def _csv_rows(path, first_col):
    rows = list(csv.reader(open(path, encoding="utf-8")))
    start = next(i for i, r in enumerate(rows) if r and r[0].strip().upper() == first_col.upper())
    return [dict(zip([h.strip() for h in rows[start]], r)) for r in rows[start + 1:] if len(r) >= len(rows[start]) - 1]


def _url(u):
    return (u or "").strip().rstrip("/").replace("http://", "https://")


def import_export(export_dir):
    export_dir = Path(export_dir)
    conns = _csv_rows(export_dir / "Connections.csv", "First Name")
    last, warm = {}, set()
    if (export_dir / "messages.csv").exists():
        for m in _csv_rows(export_dir / "messages.csv", "CONVERSATION ID"):  # only who/when, never CONTENT
            sender = _url(m.get("SENDER PROFILE URL"))
            others = [sender] if ME_URL not in sender else [_url(u) for u in (m.get("RECIPIENT PROFILE URLS") or "").split(",")]
            day = (m.get("DATE") or "")[:10]
            for o in others:
                if o and ME_URL not in o:
                    last[o] = max(last.get(o, ""), day)
                    if ME_URL not in sender:
                        warm.add(o)  # they've written to you
    with connect() as con:
        for c in conns:
            url = _url(c.get("URL"))
            if not url:
                continue
            try:
                on = datetime.strptime(c.get("Connected On", "").strip(), "%d %b %Y").date().isoformat()
            except ValueError:
                on = None
            con.execute("INSERT OR REPLACE INTO li_connections VALUES (?,?,?,?,?,?,?,?,?)",
                        (url, c["First Name"].strip(), c["Last Name"].strip(), c["Company"].strip(),
                         c["Position"].strip(), on, company_key(c["Company"]), last.get(url) or None,
                         int(url in warm)))
        n = con.execute("SELECT count(*), sum(company_key != ''), sum(warm) FROM li_connections").fetchone()
    print(f"{n[0]} connections imported ({n[1]} with a company, {n[2]} you've exchanged messages with).")


# --- matching -----------------------------------------------------------------------------------------------

def person_score(position, warm):
    p = (position or "").lower()
    s = 0
    if re.search(r"recruit|talent|hiring|\bhr\b|human resources", p):
        s += 3
    if re.search(r"data|developer|\bsde\b|software|analytics|\bml\b|\bai\b|backend|platform|devops|\bsre\b|cloud|full ?stack", p):
        s += 3
    elif re.search(r"engineer|technical staff|\bmts\b", p):
        s += 1
    if re.search(r"mechanical|electrical|instrumentation|civil|asic|design engineer|sales|account manager|auditor", p):
        s -= 3
    if re.search(r"senior|\bsr\b|lead|manager|staff|principal|architect|director", p):
        s += 1
    if re.search(r"intern|student|trainee|fresher|apprentice|simulation|aspiring|looking for", p):
        s -= 4
    if not p:
        s -= 2
    return s + 2 * bool(warm)


def candidate_jobs(con):
    """Best relevant recent job per company that has connections, as {company_key: row}."""
    rows = con.execute(
        """SELECT j.id, j.title, j.company, j.job_url, j.description, j.match_score FROM jobs j
           WHERE j.filter_reason IS NULL AND j.duplicate_of IS NULL AND j.company IS NOT NULL
             AND date(j.first_seen) >= date('now', ?)
             AND COALESCE(j.application_status, '') NOT IN ('expired', 'screening', 'failed')
             AND (j.min_years IS NULL OR j.min_years <= ?) AND j.match_score >= ?
             AND j.title NOT LIKE '%support%' AND j.title NOT LIKE '%consultant%'
           ORDER BY j.match_score DESC""", (f"-{JOB_MAX_AGE_DAYS} days", MAX_MIN_YEARS, MIN_MATCH_SCORE)).fetchall()
    have = {k for (k,) in con.execute("SELECT DISTINCT company_key FROM li_connections WHERE company_key != ''")}
    best = {}
    for r in rows:
        k = company_key(r[2])
        if k in have and k not in best:
            best[k] = r
    return best


def people_for(con, key):
    rows = con.execute(
        """SELECT url, first_name, last_name, position, warm FROM li_connections c
           WHERE company_key = ? AND (last_messaged IS NULL OR date(last_messaged) < date('now', ?))
             AND NOT EXISTS (SELECT 1 FROM li_outreach o WHERE o.conn_url = c.url
                             AND (o.status IN ('draft', 'approved')
                                  OR date(COALESCE(o.sent_at, o.created_at)) >= date('now', ?)))""",
        (key, f"-{RECONTACT_DAYS} days", f"-{RECONTACT_DAYS} days")).fetchall()
    ranked = sorted(rows, key=lambda r: -person_score(r[3], r[4]))
    return [r for r in ranked if person_score(r[3], r[4]) > 0]


def matches(n):
    with connect() as con:
        best = candidate_jobs(con)
        out = []
        for key, job in best.items():
            people = people_for(con, key)
            if people:
                out.append((job[5] or 0, job, people))
    for score, job, people in sorted(out, key=lambda x: -x[0])[:n]:
        print(f"{job[2]} | {job[1]} (score {score:.0f}) | {job[3]}")
        for url, first, last, position, warm in people[:4]:
            print(f"    {first} {last} — {position}{'  [talked before]' if warm else ''}")
    print(f"\n{len(out)} companies with a relevant job and someone to ask.")


# --- drafting -----------------------------------------------------------------------------------------------

HOOKS = me.HOOKS  # (pattern in the job description, sentence about your experience)
BASE = me.BASE_HOOK


def hooks_for(description):
    text = (description or "").lower()
    scored = sorted(((len(re.findall(p, text)), s) for p, s in HOOKS), key=lambda x: -x[0])
    picked = [s for n, s in scored if n][:2]
    return picked if len(picked) == 2 else [BASE] + picked[:1]


def compose(first, company, title, url, description):
    title = " ".join((title or "an open role").split())
    hooks = " ".join(hooks_for(description))
    return f"""Hi {first},

Hope you're doing well! I saw that {company} is hiring for {title}, and I'd love to apply: {url}

{me.REFERRAL_PITCH} {hooks}

Would you be comfortable referring me, or pointing me to the right person on the team? Happy to share my resume and anything else that helps.

Thanks!
{me.FIRST_NAME}"""


def draft(n):
    now = datetime.now().isoformat(timespec="seconds")
    made = 0
    with connect() as con:
        best = candidate_jobs(con)
        for key, (job_id, title, company, url, desc, score) in sorted(best.items(), key=lambda kv: -(kv[1][5] or 0)):
            if made >= n:
                break
            for conn_url, first, last, position, warm in people_for(con, key)[:PER_COMPANY]:
                if made >= n:
                    break
                body = compose(first.split()[0].title() if first else "there", company, title, url, desc)
                made += con.execute("INSERT OR IGNORE INTO li_outreach (conn_url, job_id, body, status, created_at) "
                                    "VALUES (?, ?, ?, 'draft', ?)", (conn_url, job_id, body, now)).rowcount
    print(f"{made} new draft(s). Review with `python linkedin/referrals.py show`.")


def compose_recruiter(first, company, job):
    """job = (job_id, title, company, url, description, score) at their company, or None."""
    seen = ""
    if job:
        seen = f" I also saw that {company} is hiring for {' '.join(job[1].split())} ({job[3]}), which looks like a strong fit."
    hooks = " ".join(hooks_for(job[4] if job else ""))
    return f"""Hi {first},

Hope you're doing well! {me.RECRUITER_PITCH} {hooks}

I'm exploring data engineering and backend roles, and I'd be grateful if you could consider me for any suitable openings at {company}.{seen} I've attached my resume.

Notice period: {me.NOTICE_DAYS} days. {me.RECRUITER_LOCATION}

Thanks so much!
{me.FIRST_NAME}"""


def recruiter_draft(n):
    now = datetime.now().isoformat(timespec="seconds")
    with connect() as con:
        best = candidate_jobs(con)
        rows = con.execute(
            """SELECT url, first_name, company, company_key, position, warm FROM li_connections c
               WHERE company_key != '' AND (last_messaged IS NULL OR date(last_messaged) < date('now', ?))
                 AND NOT EXISTS (SELECT 1 FROM li_outreach o WHERE o.conn_url = c.url
                                 AND (o.status IN ('draft', 'approved')
                                      OR date(COALESCE(o.sent_at, o.created_at)) >= date('now', ?)))""",
            (f"-{RECONTACT_DAYS} days", f"-{RECONTACT_DAYS} days")).fetchall()
        def rank(r):
            pos = r[4] or ""
            return (r[3] in best,                                              # their company has a relevant job
                    bool(re.search(r"tech|engineer|\bit\b|software|r&d|product", pos, re.I)),  # tech recruiter
                    not re.search(r"intern|student|trainee|ops|admin|payroll", pos, re.I),
                    bool(r[5]))
        picked = sorted((r for r in rows if RECRUITER.search(r[4] or "")), key=rank, reverse=True)
        made, companies = 0, set()
        for url, first, company, key, position, warm in picked:
            if made >= n:
                break
            if key in companies:  # one recruiter per company per batch
                continue
            companies.add(key)
            job = best.get(key)
            body = compose_recruiter(first.split()[0].title() if first else "there", company, job)
            made += con.execute(
                "INSERT OR IGNORE INTO li_outreach (conn_url, job_id, body, status, created_at, kind, attach_resume) "
                "VALUES (?, ?, ?, 'draft', ?, 'recruiter', 1)", (url, job[0] if job else "", body, now)).rowcount
    print(f"{made} new recruiter draft(s) (resume attached). Review with `python linkedin/referrals.py show`.")


def show(everything=False):
    with connect() as con:
        rows = con.execute(
            "SELECT o.id, o.status, c.first_name, c.last_name, c.position, c.warm, "
            "COALESCE(j.title, o.kind || ' note' || CASE o.attach_resume WHEN 1 THEN ' + resume' ELSE '' END), "
            "COALESCE(j.company, c.company), o.body, o.detail "
            "FROM li_outreach o JOIN li_connections c ON c.url = o.conn_url LEFT JOIN jobs j ON j.id = o.job_id "
            + ("" if everything else "WHERE o.status IN ('draft', 'approved') ") + "ORDER BY o.id").fetchall()
    for oid, status, first, last, position, warm, title, company, body, detail in rows:
        print(f"#{oid} [{status}] to {first} {last} ({position}){' [talked before]' if warm else ''} | {title} @ {company}"
              + (f" | {detail}" if detail and everything else ""))
        if not everything:
            print("   " + body.strip().replace("\n", "\n   ") + "\n")
    if not rows:
        print("Nothing to review.")


def set_status(ids, status):
    with connect() as con:
        if ids == ["all"]:
            n = con.execute("UPDATE li_outreach SET status = ? WHERE status = 'draft'", (status,)).rowcount
        else:
            n = sum(con.execute("UPDATE li_outreach SET status = ? WHERE id = ? AND status IN ('draft', 'approved')",
                                (status, int(i.lstrip("#")))).rowcount for i in ids)
    print(f"{n} marked {status}.")


def edit(oid):
    with connect() as con:
        row = con.execute("SELECT body FROM li_outreach WHERE id = ? AND status IN ('draft', 'approved')", (oid,)).fetchone()
        if not row:
            raise SystemExit(f"#{oid} isn't an unsent draft.")
        with tempfile.NamedTemporaryFile("w+", suffix=".txt", delete=False) as f:
            f.write(row[0])
        subprocess.call([os.environ.get("EDITOR", "nano"), f.name])
        body = Path(f.name).read_text().strip()
        os.unlink(f.name)
        con.execute("UPDATE li_outreach SET body = ? WHERE id = ?", (body, oid))
    print(f"#{oid} updated.")


# --- sending ------------------------------------------------------------------------------------------------

class Checkpoint(Exception):
    pass


def sent_today(con):
    return con.execute("SELECT count(*) FROM li_outreach WHERE status = 'sent' AND date(sent_at) = date('now', 'localtime')"
                       ).fetchone()[0]


def check_page(page):
    if re.search(r"/(checkpoint|authwall|login|uas/login)", page.url):
        raise Checkpoint(f"LinkedIn wants a login/security check ({page.url}); stopping. Run `python recorder.py linkedin login`.")


def type_message(page, box, body):
    box.click()
    lines = body.split("\n")
    for i, line in enumerate(lines):
        if line:
            page.keyboard.type(line, delay=random.uniform(*TYPE_DELAY))
        if i < len(lines) - 1:
            page.keyboard.press("Shift+Enter")  # plain Enter would send the message early


def attach_resume(page):
    """Attach the resume in the open message form; True once LinkedIn shows the file in the form."""
    form = page.locator("form.msg-form").last
    form.locator("input[type=file]").first.set_input_files(str(RESUME))
    try:
        form.get_by_text(RESUME.stem, exact=False).first.wait_for(timeout=30000)
    except Exception:
        return False
    page.wait_for_timeout(random.uniform(2, 4) * 1000)  # upload finishing
    return True


def send_one(page, url, body, dry, attach=False):
    """Returns (status, detail)."""
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_timeout(random.uniform(4, 8) * 1000)  # "read" the profile
    check_page(page)
    top = page.locator("main section").first
    if not re.search(r"\b1st\b", top.inner_text()):
        return "skipped", "not shown as a 1st-degree connection"
    msg = top.get_by_role("button", name=re.compile(r"^Message\b", re.I)).or_(
        top.get_by_role("link", name=re.compile(r"^Message\b", re.I))).first
    if not msg.count():
        return "skipped", "no Message button on the profile"
    msg.click()
    box = page.locator("div.msg-form__contenteditable[contenteditable=true]").last
    box.wait_for(timeout=20000)
    check_page(page)
    page.wait_for_timeout(3000)  # let an existing thread's history load before checking it
    # Never send twice: the job link (or the message's opening) already in this thread means it went out before.
    marker = re.search(r"https://\S+", body)
    # Without a link, use part of the longest line: LinkedIn renders the draft's line breaks, so a marker that
    # spans one (e.g. "Hi X, Hope…") never matches and the message would look unsent.
    marker = marker.group(0) if marker else max(body.split("\n"), key=len).strip()[:60]
    if page.locator(".msg-s-event-listitem__body, .msg-s-message-group__msg").filter(has_text=marker).count():
        return "sent", "already in the thread; not sent again"
    if box.inner_text().strip():
        return "failed", "message box already had text in it; left untouched"
    if dry:
        # A dry run never types: a typed-then-cleared draft once went out as a real message.
        shot = HERE / "dry-run.png"
        page.screenshot(path=str(shot))
        print(f"  --dry: composer open and empty, nothing typed; screenshot {shot}", flush=True)
        return "approved", "dry run"
    type_message(page, box, body)
    page.wait_for_timeout(random.uniform(2, 4) * 1000)
    if " ".join(box.inner_text().split()) != " ".join(body.split()):
        return "failed", "typed text doesn't match the draft; not sent (message box left as is)"
    if attach and not attach_resume(page):
        return "failed", "resume didn't show as attached; not sent (message box left as is)"
    page.locator("button.msg-form__send-button").last.click()
    page.locator(".msg-s-event-listitem__body, .msg-s-message-group__msg").filter(has_text=marker).last.wait_for(timeout=20000)
    page.wait_for_timeout(random.uniform(1, 3) * 1000)
    close = page.locator("button.msg-overlay-bubble-header__control:has(svg[data-test-icon='close-small'])").last
    if close.count():
        close.click()
    return "sent", None


def send(n, dry=False):
    from playwright.sync_api import sync_playwright
    from recorder import launch

    with connect() as con:
        room = MAX_PER_DAY - sent_today(con)
        rows = con.execute("SELECT o.id, o.conn_url, o.body, c.first_name, c.last_name, o.attach_resume FROM li_outreach o "
                           "JOIN li_connections c ON c.url = o.conn_url WHERE o.status = 'approved' ORDER BY o.id LIMIT ?",
                           (max(0, min(n, room)),)).fetchall()
    if room <= 0:
        raise SystemExit(f"Daily cap reached ({MAX_PER_DAY} LinkedIn messages today).")
    if not rows:
        raise SystemExit("No approved drafts. Review with `show`, then `approve ID…`.")
    with sync_playwright() as p:
        ctx = launch(p, "linkedin")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        for i, (oid, url, body, first, last, attach) in enumerate(rows):
            if i and not dry:
                pause = random.uniform(*PAUSE_RANGE)
                print(f"  waiting {pause:.0f}s", flush=True)
                page.wait_for_timeout(pause * 1000)
            print(f"#{oid} {first} {last}", flush=True)
            try:
                status, detail = send_one(page, url, body, dry, attach=bool(attach))
            except Checkpoint as e:
                print(f"  -> stopped: {e}")
                break
            except Exception as e:
                status, detail = "failed", f"{type(e).__name__}: {str(e)[:200]}"
            print(f"  -> {status}{': ' + detail if detail else ''}", flush=True)
            if dry:
                continue
            with connect() as con:
                con.execute("UPDATE li_outreach SET status = ?, sent_at = ?, detail = ? WHERE id = ?",
                            (status, datetime.now().isoformat(timespec="seconds") if status == "sent" else None, detail, oid))
        ctx.close()


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["import"] and len(a) == 2:
        import_export(a[1])
    elif a[:1] == ["matches"]:
        matches(int(a[1]) if len(a) > 1 else 25)
    elif a[:1] == ["recruiters"]:
        recruiter_draft(int(a[1]) if len(a) > 1 else 15)
    elif a[:1] == ["draft"]:
        draft(int(a[1]) if len(a) > 1 else 10)
    elif a[:1] == ["show"]:
        show(everything=a[1:2] == ["all"])
    elif a[:1] in (["approve"], ["skip"]) and len(a) > 1:
        set_status(a[1:], "approved" if a[0] == "approve" else "skipped")
    elif a[:1] == ["edit"] and len(a) == 2:
        edit(int(a[1].lstrip("#")))
    elif a[:1] == ["send"]:
        nums = [x for x in a[1:] if x.isdigit()]
        send(int(nums[0]) if nums else MAX_PER_DAY, dry="--dry" in a)
    else:
        sys.exit(__doc__)
