"""Email recruiters whose address was published in a job listing (contacts table, see contacts.py),
with the resume attached, through the Gmail API. Nothing is sent without review:

  python gmail/mailer.py auth                 # one-time: approve access in the browser (send-only scope)
  python gmail/mailer.py draft [N]            # write up to N new drafts (default 15) into jobs.db
  python gmail/mailer.py show [all]           # drafts awaiting review (or every outreach row)
  python gmail/mailer.py approve ID [ID…]     # mark drafts ready to send ("approve all" for every draft)
  python gmail/mailer.py skip ID [ID…]        # never send these
  python gmail/mailer.py edit ID              # open the draft's subject/body in $EDITOR
  python gmail/mailer.py send [N]             # send up to N approved drafts (daily cap MAX_PER_DAY)
  python gmail/mailer.py replies              # check Gmail for replies/bounces and list them
  python gmail/mailer.py followup draft       # draft one follow-up per sent email that got no reply in FOLLOWUP_AFTER_DAYS
  python gmail/mailer.py followup show|approve ID…|all|skip ID…|send [N]

Rules: only addresses from listings (no guessing or enrichment); one email per address per
RECONTACT_DAYS; at most one follow-up per email, only when nobody replied (and it didn't bounce);
nothing sent unless approved; slow, capped volume (first emails + follow-ups share MAX_PER_DAY) so Gmail
doesn't flag the account. The token (gmail/token.json) can send mail and read the mailbox (read-only, used
only to spot replies to these emails). Revoke it any time at https://myaccount.google.com/permissions.
"""
import base64
import os
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
import personal as me  # noqa: E402  (profile.json: name, CTC, pitch)

DB_PATH = ROOT / "jobs.db"
CREDENTIALS = HERE / "credentials.json"
TOKEN = HERE / "token.json"
RESUME = me.RESUME
SCOPES = ["https://www.googleapis.com/auth/gmail.send", "https://www.googleapis.com/auth/gmail.readonly"]
OAUTH_PORT = 8080           # must match the redirect URI registered on the OAuth client
MAX_PER_DAY = 15
PAUSE_RANGE = (60, 180)     # seconds between sends
RECONTACT_DAYS = 30
FOLLOWUP_AFTER_DAYS = 7
JOB_MAX_AGE_DAYS = 30       # don't write to listings older than this
MIN_PAY_INR = me.CURRENT_CTC_LPA * 100_000  # skip listings whose stated top pay is below the current CTC

NAME = me.NAME
LINKEDIN = me.LINKEDIN
SKILLS = ["Python", "PostgreSQL", "Kafka", "CDC", "Apache Iceberg", "DuckDB", "RabbitMQ", "Redis", "Docker",
          "Flask", "Django", "FastAPI", "Scrapy", "Selenium", "Spark", "PySpark", "SQL", "ETL", "AWS",
          "REST", "Airflow", "web scraping", "data pipelines", "microservices"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS outreach (
    id         INTEGER PRIMARY KEY,
    job_id     TEXT NOT NULL REFERENCES jobs(id),
    email      TEXT NOT NULL,
    subject    TEXT NOT NULL,
    body       TEXT NOT NULL,
    status     TEXT NOT NULL,     -- draft | approved | sent | skipped | failed
    created_at TEXT NOT NULL,
    sent_at    TEXT,
    gmail_id   TEXT,
    detail     TEXT,
    UNIQUE (job_id, email)
);
CREATE TABLE IF NOT EXISTS followups (
    id          INTEGER PRIMARY KEY,
    outreach_id INTEGER NOT NULL UNIQUE REFERENCES outreach(id),   -- at most one follow-up per email
    subject     TEXT NOT NULL,
    body        TEXT NOT NULL,
    status      TEXT NOT NULL,     -- draft | approved | sent | skipped | failed
    created_at  TEXT NOT NULL,
    sent_at     TEXT,
    gmail_id    TEXT,
    detail      TEXT
);
"""
# Added to outreach after the first version: the Gmail thread and Message-ID header (to reply in-thread),
# and what came back: 'replied' or 'bounced' (NULL = nothing yet).
LATER_COLUMNS = ("thread_id", "message_id", "reply")


def connect():
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    have = {r[1] for r in con.execute("PRAGMA table_info(outreach)")}
    for col in LATER_COLUMNS:
        if col not in have:
            con.execute(f"ALTER TABLE outreach ADD COLUMN {col} TEXT")
    return con


def matched_skills(description):
    text = (description or "").lower()
    return [s for s in SKILLS if re.search(r"(?<![\w])" + re.escape(s.lower()) + r"(?![\w])", text)]


def compose(title, company, description):
    title = " ".join((title or "the open role").split())
    at = f" at {company}" if company else ""
    skills = matched_skills(description)
    fit = (f"The role asks for {', '.join(skills[:5])}, which matches my experience. "
           if len(skills) >= 2 else "")
    subject = f"Application: {title} - {NAME}"
    body = f"""Hi,

I came across the {title} opening{at} and would like to apply. My resume is attached.

{me.EMAIL_PITCH} {fit}

A few details:
- Notice period: {me.NOTICE_DAYS} days
- Current CTC: {me.CURRENT_CTC_LPA:g} LPA; expected: {me.EXPECTED_CTC_LPA:g} LPA
- Location: {me.LOCATION_PREFERENCE}

I'd be glad to talk about how I can help the team. Thank you for your time.

Best regards,
{NAME}
{LINKEDIN}
"""
    return subject, re.sub(r"\n{3,}", "\n\n", body.replace(" \n", "\n"))


def draft(n):
    now = datetime.now().isoformat(timespec="seconds")
    with connect() as con:
        rows = con.execute(
            """SELECT j.id, j.title, j.company, j.description, c.email FROM contacts c JOIN jobs j ON j.id = c.job_id
               WHERE j.filter_reason IS NULL AND j.duplicate_of IS NULL
                 AND date(j.first_seen) >= date('now', ?)
                 -- listed pay (annualised) that tops out below the current CTC isn't worth an email
                 AND NOT (COALESCE(j.max_amount, j.min_amount) IS NOT NULL AND
                          COALESCE(j.max_amount, j.min_amount) * (CASE j.interval WHEN 'monthly' THEN 12 WHEN 'yearly' THEN 1 ELSE NULL END) < ?)
                 AND NOT EXISTS (SELECT 1 FROM outreach o WHERE o.email = c.email
                                 AND (o.job_id = c.job_id OR o.status IN ('draft', 'approved')
                                      OR date(COALESCE(o.sent_at, o.created_at)) >= date('now', ?)))
               ORDER BY j.match_score DESC""",
            (f"-{JOB_MAX_AGE_DAYS} days", MIN_PAY_INR, f"-{RECONTACT_DAYS} days")).fetchall()
        made, seen = 0, set()
        for job_id, title, company, desc, email in rows:
            if made >= n or email in seen:
                continue
            seen.add(email)
            subject, body = compose(title, company, desc)
            con.execute("INSERT OR IGNORE INTO outreach (job_id, email, subject, body, status, created_at) "
                        "VALUES (?, ?, ?, ?, 'draft', ?)", (job_id, email, subject, body, now))
            made += 1
    print(f"{made} new draft(s). Review with `python gmail/mailer.py show`.")


def show(everything=False):
    with connect() as con:
        rows = con.execute(
            "SELECT o.id, o.status, o.email, j.title, j.company, o.subject, o.body, c.context FROM outreach o "
            "JOIN jobs j ON j.id = o.job_id LEFT JOIN contacts c ON c.job_id = o.job_id AND c.email = o.email "
            + ("" if everything else "WHERE o.status IN ('draft', 'approved') ") + "ORDER BY o.id").fetchall()
    for oid, status, email, title, company, subject, body, context in rows:
        print(f"#{oid} [{status}] to {email} | {title} @ {company}")
        if everything:
            continue
        print(f"   listing says: …{(context or '')[:160]}…")
        print(f"   Subject: {subject}")
        print("   " + body.strip().replace("\n", "\n   "))
        print()
    if not rows:
        print("Nothing to review.")


def set_status(ids, status):
    with connect() as con:
        if ids == ["all"]:
            n = con.execute("UPDATE outreach SET status = ? WHERE status = 'draft'", (status,)).rowcount
        else:
            n = sum(con.execute("UPDATE outreach SET status = ? WHERE id = ? AND status IN ('draft', 'approved')",
                                (status, int(i.lstrip("#")))).rowcount for i in ids)
    print(f"{n} marked {status}.")


def edit(oid):
    with connect() as con:
        row = con.execute("SELECT subject, body FROM outreach WHERE id = ? AND status IN ('draft', 'approved')",
                          (oid,)).fetchone()
        if not row:
            raise SystemExit(f"#{oid} isn't an unsent draft.")
        with tempfile.NamedTemporaryFile("w+", suffix=".txt", delete=False) as f:
            f.write(f"Subject: {row[0]}\n\n{row[1]}")
        subprocess.call([os.environ.get("EDITOR", "nano"), f.name])
        text = Path(f.name).read_text()
        os.unlink(f.name)
        subject, _, body = text.partition("\n\n")
        con.execute("UPDATE outreach SET subject = ?, body = ? WHERE id = ?",
                    (subject.removeprefix("Subject:").strip(), body.strip() + "\n", oid))
    print(f"#{oid} updated.")


def gmail_service(interactive=False):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES) if TOKEN.exists() else None
    if creds and not creds.has_scopes(SCOPES):  # token from before read access was added
        creds = None
    if creds and not creds.valid and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception:
            creds = None
    if not creds or not creds.valid:
        if not interactive:
            raise SystemExit("Gmail isn't authorised (token expired or missing read access); "
                             "run `python gmail/mailer.py auth`.")
        flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS), SCOPES)
        creds = flow.run_local_server(port=OAUTH_PORT, open_browser=True, prompt="consent")
    TOKEN.write_text(creds.to_json())
    TOKEN.chmod(0o600)
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def sent_today(con):
    """First emails and follow-ups share the daily cap."""
    return sum(con.execute(f"SELECT COUNT(*) FROM {t} WHERE status = 'sent' AND date(sent_at) = date('now', 'localtime')"
                           ).fetchone()[0] for t in ("outreach", "followups"))


def thread_ref(service, gmail_id):
    """(thread id, Message-ID header) of a message we sent."""
    m = service.users().messages().get(userId="me", id=gmail_id, format="metadata",
                                       metadataHeaders=["Message-ID", "Message-Id"]).execute()
    hdr = next((h["value"] for h in m["payload"].get("headers", []) if h["name"].lower() == "message-id"), None)
    return m["threadId"], hdr


def reply_state(service, me, email, thread_id, sent_at):
    """'bounced', 'replied' or None, from the thread and from any mail the recruiter sent us since."""
    t = service.users().threads().get(userId="me", id=thread_id, format="metadata",
                                      metadataHeaders=["From", "Subject", "Auto-Submitted"]).execute()
    for m in t.get("messages", []):
        headers = {h["name"].lower(): h["value"] for h in m["payload"].get("headers", [])}
        sender = headers.get("from", "").lower()
        if re.search(r"mailer-daemon|postmaster", sender):
            return "bounced"
        if me not in sender and not is_auto_reply(headers):
            return "replied"
    after = int(datetime.fromisoformat(sent_at).timestamp())
    found = service.users().messages().list(userId="me", q=f"from:{email} after:{after}", maxResults=5).execute()
    for ref in found.get("messages", []):
        m = service.users().messages().get(userId="me", id=ref["id"], format="metadata",
                                           metadataHeaders=["Subject", "Auto-Submitted"]).execute()
        if not is_auto_reply({h["name"].lower(): h["value"] for h in m["payload"].get("headers", [])}):
            return "replied"
    return None


def is_auto_reply(headers):
    """Out-of-office / vacation responders aren't a real reply."""
    if headers.get("auto-submitted", "no").lower() != "no":
        return True
    return bool(re.match(r"\s*(out of (the )?office|automatic reply|auto(matic)?[- ]?reply|auto:|on leave|vacation)",
                         headers.get("subject", ""), re.I))


def check_replies(service):
    """Fill outreach.thread_id/message_id/reply for every sent email still waiting on an answer."""
    me = service.users().getProfile(userId="me").execute()["emailAddress"].lower()
    with connect() as con:
        rows = con.execute("SELECT id, email, gmail_id, thread_id, message_id, sent_at FROM outreach "
                           "WHERE status = 'sent' AND reply IS NULL AND gmail_id IS NOT NULL").fetchall()
    for oid, email, gid, tid, mid, sent_at in rows:
        try:
            if not tid or not mid:
                tid, mid = thread_ref(service, gid)
            state = reply_state(service, me, email, tid, sent_at)
        except Exception as e:  # one unreadable thread shouldn't stop the rest
            print(f"  #{oid}: couldn't check ({type(e).__name__})", flush=True)
            continue
        with connect() as con:
            con.execute("UPDATE outreach SET thread_id = ?, message_id = ?, reply = ? WHERE id = ?", (tid, mid, state, oid))


def send(n):
    with connect() as con:
        room = MAX_PER_DAY - sent_today(con)
        rows = con.execute("SELECT id, email, subject, body FROM outreach WHERE status = 'approved' ORDER BY id LIMIT ?",
                           (max(0, min(n, room)),)).fetchall()
    if room <= 0:
        raise SystemExit(f"Daily cap reached ({MAX_PER_DAY} emails today).")
    if not rows:
        raise SystemExit("No approved drafts. Review with `show`, then `approve ID…`.")
    service = gmail_service()
    resume = RESUME.read_bytes()
    for i, (oid, email, subject, body) in enumerate(rows):
        if i:
            pause = random.uniform(*PAUSE_RANGE)
            print(f"  waiting {pause:.0f}s", flush=True)
            time.sleep(pause)
        msg = EmailMessage()
        msg["To"], msg["Subject"] = email, subject   # From: Gmail fills in the authorised account
        msg.set_content(body)
        msg.add_attachment(resume, maintype="application", subtype="pdf", filename=RESUME.name)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        now = datetime.now().isoformat(timespec="seconds")
        try:
            res = service.users().messages().send(userId="me", body={"raw": raw}).execute()
            status, gid, detail = "sent", res.get("id"), None
        except Exception as e:
            status, gid, detail = "failed", None, f"{type(e).__name__}: {str(e)[:200]}"
        tid = mid = None
        if gid:
            try:
                tid, mid = thread_ref(service, gid)
            except Exception:
                pass  # check_replies fills these in later
        with connect() as con:
            con.execute("UPDATE outreach SET status = ?, sent_at = ?, gmail_id = ?, detail = ?, thread_id = ?, "
                        "message_id = ? WHERE id = ?", (status, now, gid, detail, tid, mid, oid))
        print(f"#{oid} -> {email}: {status}{' ' + detail if detail else ''}", flush=True)


def compose_followup(title, company, subject, sent_at):
    title = " ".join((title or "the open role").split())
    at = f" at {company}" if company else ""
    day = datetime.fromisoformat(sent_at)
    body = f"""Hi,

I'm following up on my application for the {title} role{at}, which I sent on {day.day} {day:%B}. I'm still very interested, and I'd be glad to share anything else you need or to talk at a time that suits you.

Thank you,
{NAME}
{LINKEDIN}
"""
    return ("" if subject.lower().startswith("re:") else "Re: ") + subject, body


def followup_draft():
    service = gmail_service()
    print("Checking Gmail for replies…", flush=True)
    check_replies(service)
    now = datetime.now().isoformat(timespec="seconds")
    with connect() as con:
        rows = con.execute(
            """SELECT o.id, j.title, j.company, o.subject, o.sent_at FROM outreach o JOIN jobs j ON j.id = o.job_id
               WHERE o.status = 'sent' AND o.reply IS NULL AND o.thread_id IS NOT NULL
                 AND date(o.sent_at) <= date('now', 'localtime', ?)
                 AND NOT EXISTS (SELECT 1 FROM followups f WHERE f.outreach_id = o.id)
               ORDER BY o.sent_at""", (f"-{FOLLOWUP_AFTER_DAYS} days",)).fetchall()
        for oid, title, company, subject, sent_at in rows:
            fs, fb = compose_followup(title, company, subject, sent_at)
            con.execute("INSERT INTO followups (outreach_id, subject, body, status, created_at) VALUES (?, ?, ?, 'draft', ?)",
                        (oid, fs, fb, now))
        replied = con.execute("SELECT COUNT(*) FROM outreach WHERE reply = 'replied'").fetchone()[0]
        bounced = con.execute("SELECT COUNT(*) FROM outreach WHERE reply = 'bounced'").fetchone()[0]
    print(f"{len(rows)} follow-up draft(s). {replied} email(s) got a reply, {bounced} bounced (no follow-up for those).")


def followup_show(everything=False):
    with connect() as con:
        rows = con.execute(
            "SELECT f.id, f.status, o.email, j.title, j.company, date(o.sent_at), f.subject, f.body FROM followups f "
            "JOIN outreach o ON o.id = f.outreach_id JOIN jobs j ON j.id = o.job_id "
            + ("" if everything else "WHERE f.status IN ('draft', 'approved') ") + "ORDER BY f.id").fetchall()
    for fid, status, email, title, company, sent_day, subject, body in rows:
        print(f"F{fid} [{status}] to {email} | {title} @ {company} | first email {sent_day}")
        if not everything:
            print(f"   Subject: {subject}")
            print("   " + body.strip().replace("\n", "\n   ") + "\n")
    if not rows:
        print("No follow-ups to review.")


def followup_set_status(ids, status):
    with connect() as con:
        if ids == ["all"]:
            n = con.execute("UPDATE followups SET status = ? WHERE status = 'draft'", (status,)).rowcount
        else:
            n = sum(con.execute("UPDATE followups SET status = ? WHERE id = ? AND status IN ('draft', 'approved')",
                                (status, int(i.upper().lstrip("#F")))).rowcount for i in ids)
    print(f"{n} follow-up(s) marked {status}.")


def followup_send(n):
    with connect() as con:
        room = MAX_PER_DAY - sent_today(con)
        rows = con.execute(
            "SELECT f.id, o.id, o.email, o.thread_id, o.message_id, o.sent_at, f.subject, f.body FROM followups f "
            "JOIN outreach o ON o.id = f.outreach_id WHERE f.status = 'approved' ORDER BY f.id LIMIT ?",
            (max(0, min(n, room)),)).fetchall()
    if room <= 0:
        raise SystemExit(f"Daily cap reached ({MAX_PER_DAY} emails today).")
    if not rows:
        raise SystemExit("No approved follow-ups. Review with `followup show`, then `followup approve ID…`.")
    service = gmail_service()
    me = service.users().getProfile(userId="me").execute()["emailAddress"].lower()
    for i, (fid, oid, email, tid, mid, sent_at, subject, body) in enumerate(rows):
        if i:
            pause = random.uniform(*PAUSE_RANGE)
            print(f"  waiting {pause:.0f}s", flush=True)
            time.sleep(pause)
        now = datetime.now().isoformat(timespec="seconds")
        state = reply_state(service, me, email, tid, sent_at)  # they may have answered since the draft
        if state:
            with connect() as con:
                con.execute("UPDATE outreach SET reply = ? WHERE id = ?", (state, oid))
                con.execute("UPDATE followups SET status = 'skipped', detail = ? WHERE id = ?", (f"{state} before sending", fid))
            print(f"F{fid} -> {email}: skipped ({state})", flush=True)
            continue
        msg = EmailMessage()
        msg["To"], msg["Subject"] = email, subject
        if mid:  # reply in the same conversation on the recruiter's side too
            msg["In-Reply-To"] = msg["References"] = mid
        msg.set_content(body)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        try:
            res = service.users().messages().send(userId="me", body={"raw": raw, "threadId": tid}).execute()
            status, gid, detail = "sent", res.get("id"), None
        except Exception as e:
            status, gid, detail = "failed", None, f"{type(e).__name__}: {str(e)[:200]}"
        with connect() as con:
            con.execute("UPDATE followups SET status = ?, sent_at = ?, gmail_id = ?, detail = ? WHERE id = ?",
                        (status, now, gid, detail, fid))
        print(f"F{fid} -> {email}: {status}{' ' + detail if detail else ''}", flush=True)


def replies():
    check_replies(gmail_service())
    with connect() as con:
        rows = con.execute("SELECT o.reply, o.email, j.title, j.company, date(o.sent_at) FROM outreach o "
                           "JOIN jobs j ON j.id = o.job_id WHERE o.reply IS NOT NULL ORDER BY o.reply DESC, o.sent_at"
                           ).fetchall()
    for reply, email, title, company, day in rows:
        print(f"[{reply}] {email} | {title} @ {company} | sent {day}")
    if not rows:
        print("No replies or bounces yet.")


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["auth"]:
        gmail_service(interactive=True)
        print("Authorised; token saved to gmail/token.json (send + read-only).")
    elif a[:1] == ["draft"]:
        draft(int(a[1]) if len(a) > 1 else 15)
    elif a[:1] == ["show"]:
        show(everything=a[1:2] == ["all"])
    elif a[:1] in (["approve"], ["skip"]) and len(a) > 1:
        set_status(a[1:], "approved" if a[0] == "approve" else "skipped")
    elif a[:1] == ["edit"] and len(a) == 2:
        edit(int(a[1].lstrip("#")))
    elif a[:1] == ["send"]:
        send(int(a[1]) if len(a) > 1 else MAX_PER_DAY)
    elif a[:1] == ["replies"]:
        replies()
    elif a[:2] == ["followup", "draft"]:
        followup_draft()
    elif a[:1] == ["followup"] and a[1:2] in ([], ["show"]):
        followup_show(everything=a[2:3] == ["all"])
    elif a[:2] in (["followup", "approve"], ["followup", "skip"]) and len(a) > 2:
        followup_set_status(a[2:], "approved" if a[1] == "approve" else "skipped")
    elif a[:2] == ["followup", "send"]:
        followup_send(int(a[2]) if len(a) > 2 else MAX_PER_DAY)
    else:
        sys.exit(__doc__)
