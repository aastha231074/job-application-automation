"""Scrape LinkedIn, Indeed, Naukri, Glassdoor (via jobspy) plus Foundit, Hirist, Instahyre, Shine and Wellfound
(via sources.py) for roles matching the resume, score each
posting against resume skills, and store everything in a SQLite DB with de-duplication.

Jobs found by a run for the first time have jobs.first_run_id = that run's id.

De-duplication:
  1. Same posting      -> primary key is the site's job id (li-…, in-…, nk-…, gd-…).
                          Seen again: only last_seen is updated.
  2. Same job elsewhere -> fingerprint of normalized company + title + city. A posting whose
     (cross-site/repost)   fingerprint already exists is stored with duplicate_of = first job's id
                          and is not reported as new.

Usage:
  python scrape_jobs.py                          # crawl and store in jobs.db
  python scrape_jobs.py --seed job_matches.csv   # one-time: mark an old CSV's jobs as already seen
  python scrape_jobs.py --deep                   # Hirist + Foundit only: many terms/pages, 30-day lookback

New, relevant jobs from the latest run:
  SELECT match_score, title, company, location, job_url FROM jobs
  WHERE first_run_id = (SELECT MAX(run_id) FROM runs)
    AND duplicate_of IS NULL AND filter_reason IS NULL
  ORDER BY match_score DESC;
"""
import argparse
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
from jobspy import scrape_jobs

import contacts
import sources

HERE = Path(__file__).resolve().parent
DB_PATH = HERE / "jobs.db"

SEARCH_TERMS = [
    "Data Engineer",
    "Python Developer",
    "Backend Engineer Python",
    "Software Engineer Data Pipeline",
    "ETL Developer",
    "Kafka Engineer",
    "Web Scraping Engineer",
]
LOCATIONS = ["India", "Chandigarh"]
SITES = ["linkedin", "indeed", "naukri", "glassdoor"]  # via jobspy
EXTRA_SITES = list(sources.FETCHERS)  # foundit, hirist, instahyre, shine, wellfound (India-wide)
FIRST_RUN_HOURS = 24 * 14  # look back 2 weeks on an empty DB
REPEAT_RUN_HOURS = 24 * 3  # later runs only need recent postings; overlap is handled by dedup

# Resume skills -> weight
SKILLS = {
    r"\bpython\b": 3, r"\bsql\b": 2, r"postgres": 3, r"\bkafka\b": 3, r"iceberg": 3,
    r"duckdb": 2, r"\bcdc\b|change data capture|debezium": 3, r"\betl\b|\belt\b": 2,
    r"data pipeline|ingestion": 3, r"rabbitmq": 2, r"redis": 2, r"docker": 2, r"kubernetes": 1,
    r"microservice": 2, r"trino|presto": 2, r"airflow": 1, r"spark|pyspark": 1, r"snowflake": 1,
    r"great expectations|data quality": 2, r"scrap(y|ing)|crawler|selenium": 3, r"\bs3\b|\baws\b": 1,
    r"prometheus|grafana": 1, r"ci/cd|gitlab": 1, r"\blinux\b": 1, r"rest api|fastapi|django|flask": 1,
}
SENIOR_TITLE = re.compile(r"\b(?:senior|sr\.?|lead|principal|staff|manager|head|architect|director|vp|iii|iv|vp|avp|svp|evp)\b|\b(sde|swe|engineer|developer) (3|4|5)\b", re.I)
JUNIOR_TITLE = re.compile(r"\b(?:intern|internship|trainee|fresher)\b", re.I)
OFF_STACK_TITLE = re.compile(r"\bjava\b|golang|\.net|c#|salesforce|\bsap\b", re.I)
NOT_A_FIT_TITLE = re.compile(r"\b(faculty|trainer|teacher|lecturer|tutor|walk[- ]?ins?|gtm engineer)\b", re.I)
QA_TITLE = re.compile(r"\b(test|tester|testing|qa|quality (engineer|analyst|assurance))\b", re.I)
YEARS = re.compile(r"(\d{1,2})\s*(?:\+|-\s*\d{1,2}|to\s*\d{1,2})?\s*(?:\+\s*)?(?:years?|yrs?)\b", re.I)
NAUKRI_YEARS = r"-(\d+)-to-\d+-years"
MAX_MIN_YEARS = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    scraped     INTEGER,
    new_jobs    INTEGER,
    seen_before INTEGER,
    cross_dupes INTEGER
);

CREATE TABLE IF NOT EXISTS jobs (
    id               TEXT PRIMARY KEY,      -- site job id, e.g. li-4459501014
    site             TEXT NOT NULL,
    title            TEXT,
    company          TEXT,
    location         TEXT,
    job_url          TEXT,
    date_posted      TEXT,
    min_years        REAL,
    experience_range TEXT,
    is_remote        INTEGER,
    job_type         TEXT,
    min_amount       REAL,
    max_amount       REAL,
    interval         TEXT,
    skills           TEXT,
    description      TEXT,
    match_score      REAL,
    filter_reason    TEXT,                  -- NULL = relevant; else why it was excluded
    fingerprint      TEXT NOT NULL,
    duplicate_of     TEXT REFERENCES jobs(id),
    first_seen       TEXT NOT NULL,
    last_seen        TEXT NOT NULL,
    first_run_id     INTEGER REFERENCES runs(run_id),
    listing_type     TEXT,                  -- foundit: quick_apply | external
    application_status TEXT,              -- NULL = not applied; applied | already_applied | screening | external | failed
    applied_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_fingerprint ON jobs(fingerprint);
CREATE INDEX IF NOT EXISTS idx_jobs_first_run ON jobs(first_run_id);
"""

URL_ID_PATTERNS = [
    ("li", re.compile(r"linkedin\.com/jobs/view/(\d+)")),
    ("in", re.compile(r"indeed\.com/viewjob\?jk=(\w+)")),
    ("nk", re.compile(r"naukri\.com/job-listings-.*-(\d+)$")),
    ("gd", re.compile(r"glassdoor\.[\w.]+/job-listing/j\?jl=(\d+)")),
]
COMPANY_SUFFIX = re.compile(
    r"\b(?:pvt|private|ltd|limited|inc|llc|llp|corp|corporation|co|india|technologies|technology|solutions|services)\b")


def job_id_from_url(url):
    for prefix, pat in URL_ID_PATTERNS:
        m = pat.search(str(url or ""))
        if m:
            return f"{prefix}-{m.group(1)}"
    return None


def _norm(text) -> str:
    text = str(text or "").lower()
    text = re.sub(r"\(.*?\)", " ", text)  # "(hiring for a client)", "(remote)"
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def fingerprint(company, title, location) -> str:
    comp = re.sub(r"\s+", " ", COMPANY_SUFFIX.sub(" ", _norm(company))).strip()
    city = _norm(str(location or "").split(",")[0])
    return f"{comp}|{_norm(title)}|{city}"


def min_years(text: str):
    nums = [int(m.group(1)) for m in YEARS.finditer(text or "") if int(m.group(1)) <= 20]
    return min(nums) if nums else None


def score(row) -> float:
    text = " ".join(str(row.get(c, "") or "") for c in ("title", "description", "skills")).lower()
    s = sum(w for pat, w in SKILLS.items() if re.search(pat, text))
    yrs = row.get("min_years")
    if pd.notna(yrs):
        if yrs > MAX_MIN_YEARS:
            s -= 3 * (yrs - MAX_MIN_YEARS)
        elif 1 <= yrs <= 3:
            s += 3
    return s


def filter_reason(row):
    title = re.sub(r"[_|]+", " ", str(row.get("title", "")))  # "tester_Chennai_5+ yrs" -> "tester Chennai 5+ yrs"
    if SENIOR_TITLE.search(title):
        return "senior title"
    if JUNIOR_TITLE.search(title):
        return "intern/fresher"
    if OFF_STACK_TITLE.search(title):
        return "off-stack"
    if QA_TITLE.search(title):
        return "qa/testing"
    if NOT_A_FIT_TITLE.search(title):
        return "teaching/walk-in"
    title_years = min_years(title)
    if title_years is not None and title_years > MAX_MIN_YEARS:  # "… 5+ yrs …" in the title itself
        return f"needs {title_years}+ yrs"
    if pd.notna(row.get("min_years")) and row["min_years"] > MAX_MIN_YEARS:
        return f"needs {int(row['min_years'])}+ yrs"
    return None


def enrich(jobs: pd.DataFrame) -> pd.DataFrame:
    """Add min_years, match_score, filter_reason and fingerprint columns."""
    jobs = jobs.copy()
    for col in ("description", "skills", "experience_range"):
        if col not in jobs.columns:
            jobs[col] = None
    exp_src = jobs["experience_range"].fillna("").astype(str) + " " + jobs["description"].fillna("").astype(str)
    url_yrs = jobs["job_url"].astype(str).str.extract(NAUKRI_YEARS)[0].astype(float)  # Naukri's URL is authoritative
    jobs["min_years"] = url_yrs.fillna(exp_src.map(min_years))
    jobs["match_score"] = jobs.apply(score, axis=1)
    jobs["filter_reason"] = jobs.apply(filter_reason, axis=1)
    jobs["fingerprint"] = [fingerprint(c, t, l) for c, t, l in zip(jobs["company"], jobs["title"], jobs["location"])]
    return jobs


def crawl(hours_old: int) -> pd.DataFrame:
    frames = []
    for term in SEARCH_TERMS:
        for loc in LOCATIONS:
            try:
                df = scrape_jobs(
                    site_name=SITES,
                    search_term=term,
                    location=loc,
                    results_wanted=40,
                    hours_old=hours_old,
                    country_indeed="India",
                    fetch_description=True,
                    verbose=0,
                )
                print(f"{term!r:35} {loc:10} -> {len(df)}", flush=True)
                if len(df):
                    frames.append(df)
            except Exception as e:  # one site failing shouldn't kill the run
                print(f"{term!r:35} {loc:10} !! {type(e).__name__}: {str(e)[:120]}", flush=True)
            time.sleep(2)
    for term in SEARCH_TERMS:
        rows = sources.fetch_all(term, hours_old, EXTRA_SITES)
        if rows:
            frames.append(pd.DataFrame(rows))
    if not frames:
        return pd.DataFrame()
    jobs = pd.concat(frames, ignore_index=True)
    jobs["id"] = jobs["id"].fillna(jobs["job_url"].map(job_id_from_url))
    return jobs.dropna(subset=["id"]).drop_duplicates(subset=["id"])


COLUMNS = ["id", "site", "title", "company", "location", "job_url", "date_posted", "min_years",
           "experience_range", "is_remote", "job_type", "min_amount", "max_amount", "interval",
           "skills", "description", "match_score", "filter_reason", "fingerprint", "listing_type"]


def _clean(v):
    """Convert pandas/numpy values to something sqlite3 accepts."""
    if isinstance(v, (list, tuple)):
        return ", ".join(map(str, v))
    if v is None or pd.isna(v):
        return None
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if hasattr(v, "item"):  # numpy scalar
        v = v.item()
    return int(v) if isinstance(v, bool) else v


def store(con: sqlite3.Connection, jobs: pd.DataFrame, run_id, now: str):
    """Insert unseen jobs and refresh last_seen on seen ones. Returns (new_ids, seen_before, cross_dupes)."""
    known_ids = {r[0] for r in con.execute("SELECT id FROM jobs")}
    # fingerprint -> canonical job id (the first posting of that job we ever stored)
    canonical = dict(con.execute("SELECT fingerprint, id FROM jobs WHERE duplicate_of IS NULL"))

    seen_before = jobs[jobs["id"].isin(known_ids)]
    con.executemany("UPDATE jobs SET last_seen = ? WHERE id = ?", [(now, i) for i in seen_before["id"]])

    # Within one batch, the highest-scoring posting of a fingerprint becomes canonical
    fresh = jobs[~jobs["id"].isin(known_ids)].sort_values("match_score", ascending=False)
    insert = (f"INSERT INTO jobs ({', '.join(COLUMNS)}, duplicate_of, first_seen, last_seen, first_run_id) "
              f"VALUES ({', '.join('?' * (len(COLUMNS) + 4))})")
    new_ids, cross_dupes = [], 0
    for _, row in fresh.iterrows():
        dup_of = canonical.get(row["fingerprint"])
        if dup_of:
            cross_dupes += 1
        else:
            canonical[row["fingerprint"]] = row["id"]
            new_ids.append(row["id"])
        con.execute(insert, [_clean(row.get(c)) for c in COLUMNS] + [dup_of, now, now, run_id])
    return new_ids, len(seen_before), cross_dupes


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    cols = [r[1] for r in con.execute("PRAGMA table_info(jobs)")]
    for col in ("listing_type TEXT", "application_status TEXT", "applied_at TEXT"):  # DBs from before these existed
        if col.split()[0] not in cols:
            con.execute(f"ALTER TABLE jobs ADD COLUMN {col}")
    return con


def seed(csv_path: str):
    """Mark jobs from an earlier CSV export as already seen so they never come back as new."""
    df = pd.read_csv(csv_path)
    df["id"] = df["job_url"].map(job_id_from_url)
    df = enrich(df.dropna(subset=["id"]).drop_duplicates(subset=["id"]))
    first_seen = datetime.fromtimestamp(Path(csv_path).stat().st_mtime).isoformat(timespec="seconds")
    with connect() as con:
        new_ids, seen, dupes = store(con, df, None, first_seen)
    print(f"Seeded {len(new_ids)} jobs from {csv_path} ({dupes} cross-site duplicates, {seen} already in DB)")


def run():
    now = datetime.now().isoformat(timespec="seconds")
    with connect() as con:
        has_history = con.execute("SELECT EXISTS (SELECT 1 FROM jobs)").fetchone()[0]
        run_id = con.execute("INSERT INTO runs (started_at) VALUES (?)", (now,)).lastrowid

    hours = REPEAT_RUN_HOURS if has_history else FIRST_RUN_HOURS
    print(f"Run {run_id}: looking back {hours}h\n")
    jobs = crawl(hours)
    if jobs.empty:
        print("Nothing scraped.")
        return
    jobs = enrich(jobs)

    with connect() as con:
        new_ids, seen_before, cross_dupes = store(con, jobs, run_id, now)
        con.execute(
            "UPDATE runs SET finished_at=?, scraped=?, new_jobs=?, seen_before=?, cross_dupes=? WHERE run_id=?",
            (datetime.now().isoformat(timespec="seconds"), len(jobs), len(new_ids), seen_before, cross_dupes, run_id),
        )
        relevant = con.execute(
            "SELECT COUNT(*) FROM jobs WHERE first_run_id = ? AND duplicate_of IS NULL AND filter_reason IS NULL",
            (run_id,),
        ).fetchone()[0]
        new_contacts = contacts.build(con)

    print(f"\nRun {run_id}: scraped {len(jobs)} | seen before {seen_before} | cross-site/repost duplicates "
          f"{cross_dupes} | new {len(new_ids)} ({relevant} relevant after filters) | "
          f"{new_contacts} new recruiter emails -> {DB_PATH.name}")


DEEP_TERMS = ["data engineer", "python", "python developer", "backend developer", "backend engineer", "django",
              "fastapi", "flask", "kafka", "etl", "big data", "pyspark", "sql", "postgresql", "aws data engineer",
              "data pipeline", "web scraping", "airflow", "microservices", "software engineer", "software developer",
              "data platform", "snowflake", "devops", "mlops", "api developer"]


def deep_crawl(days=30, pages=3):
    """Hirist + Foundit only: many search terms, several result pages each, 30-day lookback.
    These are the two sites with apply scripts and few new jobs per normal crawl."""
    from urllib.parse import quote
    now = datetime.now().isoformat(timespec="seconds")
    cutoff = datetime.now() - pd.Timedelta(days=days)
    rows = []
    real_get = sources._get
    try:
        for t in DEEP_TERMS:
            for page in range(pages):
                try:
                    data = real_get(f"https://gladiator.hirist.tech/job/search?query={quote(t)}&page={page}&size=60")["data"]
                except Exception as e:
                    print("hirist", t, page, "!!", str(e)[:80]); break
                sources._get = lambda *a, **k: {"data": data}  # feed this page through the normal row mapping
                rows += sources.hirist(t, cutoff, want=60)
                sources._get = real_get
                if len(data) < 60:
                    break
                time.sleep(1.2)
            for start in range(0, 50 * pages, 50):
                try:
                    data = real_get(f"https://www.foundit.in/middleware/jobsearch?sort=1&limit=50&start={start}"
                                    f"&query={quote(t)}&locations=India",
                                    headers={"Accept": "application/json", "Referer": "https://www.foundit.in/"}
                                    )["jobSearchResponse"]["data"]
                except Exception as e:
                    print("foundit", t, start, "!!", str(e)[:80]); break
                sources._get = lambda *a, **k: {"jobSearchResponse": {"data": data}}
                rows += sources.foundit(t, cutoff, want=50)
                sources._get = real_get
                if len(data) < 50:
                    break
                time.sleep(1.5)
    finally:
        sources._get = real_get
    jobs = enrich(pd.DataFrame(rows).drop_duplicates("id"))
    with connect() as con:
        run_id = con.execute("INSERT INTO runs (started_at) VALUES (?)", (now,)).lastrowid
        new_ids, seen, dupes = store(con, jobs, run_id, now)
        typed = jobs.dropna(subset=["listing_type"])
        con.executemany("UPDATE jobs SET listing_type = ? WHERE id = ?", list(zip(typed.listing_type, typed.id)))
        con.execute("UPDATE runs SET finished_at=?, scraped=?, new_jobs=?, seen_before=?, cross_dupes=? WHERE run_id=?",
                    (datetime.now().isoformat(timespec="seconds"), len(jobs), len(new_ids), seen, dupes, run_id))
    print(f"Deep run {run_id}: scraped {len(jobs)} | seen before {seen} | duplicates {dupes} | new {len(new_ids)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", metavar="CSV", help="mark jobs in an earlier CSV export as already seen, then exit")
    ap.add_argument("--deep", action="store_true", help="deep crawl of Hirist + Foundit only (more terms/pages, 30 days)")
    args = ap.parse_args()
    if args.seed:
        seed(args.seed)
    elif args.deep:
        deep_crawl()
    else:
        run()
