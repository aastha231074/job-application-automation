"""Recruiter / HR contact emails published in job descriptions already stored in jobs.db.

Only addresses the poster put in the listing are collected (e.g. "send your CV to hr@acme.com");
nothing is guessed, enriched or scraped from profiles. Addresses that clearly aren't for applications
(privacy, accommodation requests, no-reply, …) are skipped.

  python contacts.py            # (re)build the contacts table from jobs.db
  python contacts.py list [N]   # relevant, not-yet-applied jobs with a contact email
"""
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).with_name("jobs.db")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
NOT_FOR_APPLICATIONS = re.compile(
    r"privacy|gdpr|dpo|data\.?protection|accommodat|accessib|disabilit|no-?reply|donotreply|"
    r"support@|help@|legal|compliance|fraud|abuse|security@|ethics|grievance|press@|media@|investor|"
    r"impersonat|purported|scam|phishing|notification|unsolicited|adjustments@|askus@|opt\.?out|unsubscribe|secure@|brassring|recruiting operations")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")

SCHEMA = """
CREATE TABLE IF NOT EXISTS contacts (
    job_id     TEXT NOT NULL REFERENCES jobs(id),
    email      TEXT NOT NULL,
    context    TEXT,              -- the sentence around the address in the listing
    found_at   TEXT NOT NULL,
    PRIMARY KEY (job_id, email)
);
CREATE INDEX IF NOT EXISTS idx_contacts_email ON contacts(email);
"""


def extract(description: str):
    """Yield (email, context) pairs from a job description."""
    seen = set()
    description = description.replace("\\_", "_")  # markdown-escaped underscores (mbrdi\_recruitment@…)
    for m in EMAIL.finditer(description):
        email = m.group(0).rstrip(".").lower()
        if email in seen or email.endswith(IMAGE_EXT) or NOT_FOR_APPLICATIONS.search(email):
            continue
        context = " ".join(description[max(0, m.start() - 120): m.end() + 40].split())
        if NOT_FOR_APPLICATIONS.search(context.lower()):
            continue
        seen.add(email)
        yield email, context


def build(con):
    con.executescript(SCHEMA)
    now = datetime.now().isoformat(timespec="seconds")
    n = 0
    for job_id, desc in con.execute("SELECT id, description FROM jobs WHERE description LIKE '%@%'").fetchall():
        for email, context in extract(desc):
            n += con.execute("INSERT OR IGNORE INTO contacts (job_id, email, context, found_at) VALUES (?,?,?,?)",
                             (job_id, email, context, now)).rowcount
    con.commit()
    return n


def main(args):
    con = sqlite3.connect(DB_PATH)
    if not args:
        new = build(con)
        total = con.execute("SELECT COUNT(*), COUNT(DISTINCT email) FROM contacts").fetchone()
        print(f"{new} new contact(s); {total[0]} job/email pairs, {total[1]} distinct emails in jobs.db")
    elif args[0] == "list":
        limit = int(args[1]) if len(args) > 1 else 50
        rows = con.execute(
            "SELECT j.id, j.site, j.title, j.company, c.email, COALESCE(j.application_status, '') "
            "FROM contacts c JOIN jobs j ON j.id = c.job_id "
            "WHERE j.filter_reason IS NULL ORDER BY j.match_score DESC LIMIT ?", (limit,)).fetchall()
        for r in rows:
            print(f"{r[0]:<18} {r[1]:<9} {r[2][:45]:<45} | {(r[3] or '')[:22]:<22} | {r[4]:<35} {r[5]}")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
