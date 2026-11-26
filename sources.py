"""Job sources not covered by jobspy. Each fetcher returns rows with jobspy's column names so
scoring and de-duplication in scrape_jobs.py treat them the same way.

Sites (public JSON endpoints, no login):
  foundit   - foundit.in (formerly Monster India)
  hirist    - hirist.tech (IT/tech jobs)
  instahyre - instahyre.com (no posting date or experience in search results)
  shine     - shine.com
  wellfound - wellfound.com (startups; server-rendered role pages, not an API)
"""
import ast
import json
import re
import time
from datetime import datetime, timedelta
from urllib.parse import quote

from curl_cffi import requests

PAGE_DELAY = 1.5  # seconds between requests to the same site


def _get(url, retries=2, **kw):
    for attempt in range(retries + 1):
        r = requests.get(url, impersonate="chrome", timeout=25, **kw)
        if r.status_code != 429 or attempt == retries:
            break
        wait = int(r.headers.get("Retry-After") or 30 * (attempt + 1))  # rate limited: back off
        print(f"    429 from {url.split('/')[2]}, waiting {wait}s", flush=True)
        time.sleep(wait)
    r.raise_for_status()
    return r.json()


def _from_ms(ms):
    try:
        return datetime.fromtimestamp(int(ms) / 1000)
    except (TypeError, ValueError):
        return None


def _exp_range(lo, hi):
    if lo is None and hi is None:
        return None
    if hi is None:
        return f"{lo}+ years"
    return f"{lo if lo is not None else 0}-{hi} years"


def foundit(term, cutoff, want=40):
    data = _get(
        f"https://www.foundit.in/middleware/jobsearch?sort=1&limit={want}&start=0&query={quote(term)}&locations=India",
        headers={"Accept": "application/json", "Referer": "https://www.foundit.in/"},
    )["jobSearchResponse"]["data"]
    rows = []
    for j in data:
        job_id = j.get("jobId") or j.get("id")
        if not job_id:
            continue
        posted = _from_ms(j.get("createdAt"))
        if posted and posted < cutoff:
            continue

        def years(field):
            v = j.get(field)
            v = ast.literal_eval(v) if isinstance(v, str) else v
            return (v or {}).get("years")

        lo, hi = years("minimumExperience"), years("maximumExperience")
        rows.append({
            "id": f"fi-{job_id}", "site": "foundit", "title": j.get("title"),
            "company": j.get("companyName"), "location": j.get("locations"),
            "job_url": "https://www.foundit.in" + j["seoJdUrl"] if j.get("seoJdUrl") else j.get("redirectUrl"),
            "date_posted": posted.date() if posted else None,
            "experience_range": None if lo == hi == 0 else _exp_range(lo, hi),  # 0-0 means "not given"
            "skills": j.get("skills"),
            # Jobs without a redirect show "Quick Apply" on Foundit, including scraped ones whose
            # quickApplyJob flag is 0; jobs with redirectUrl/applyUrl send you to another site.
            "listing_type": "external" if j.get("redirectUrl") or j.get("applyUrl") else "quick_apply",
        })
    return rows


def hirist(term, cutoff, want=40):
    data = _get(f"https://gladiator.hirist.tech/job/search?query={quote(term)}&page=0&size={want}")["data"]
    rows = []
    for j in data:
        posted = _from_ms(j.get("createdTimeMs"))
        if posted and posted < cutoff:
            continue
        rows.append({
            "id": f"hr-{j['id']}", "site": "hirist", "title": j.get("title"),
            "company": (j.get("companyData") or {}).get("companyName"),
            "location": ", ".join(l["name"] for l in j.get("locations") or [] if l.get("name")),
            "job_url": j.get("jobDetailUrl"), "date_posted": posted.date() if posted else None,
            "experience_range": _exp_range(j.get("min"), j.get("max")),
            "is_remote": bool(j.get("workFromHome")),
            "skills": ", ".join(t["name"] for t in j.get("tags") or [] if t.get("name")),
        })
    return rows


# Instahyre ignores free-text keywords; it filters by skill. Search term -> skill.
INSTAHYRE_SKILLS = {
    "Data Engineer": "Data Engineering",
    "Python Developer": "Python",
    "Backend Engineer Python": "Django",
    "Software Engineer Data Pipeline": "Data Pipeline",
    "ETL Developer": "ETL",
    "Kafka Engineer": "Apache Kafka",
    "Web Scraping Engineer": "Web Scraping",
}


def instahyre(term, cutoff, want=35):
    # Search results carry no posting date; repeat runs rely on de-duplication instead.
    skill = INSTAHYRE_SKILLS.get(term)
    if not skill:
        return []
    data = _get(f"https://www.instahyre.com/api/v1/job_search?skills={quote(skill)}&limit={want}&offset=0")["objects"]
    return [{
        "id": f"ih-{j['id']}", "site": "instahyre", "title": j.get("candidate_title") or j.get("title"),
        "company": (j.get("employer") or {}).get("company_name"), "location": j.get("locations"),
        "job_url": j.get("public_url"), "skills": ", ".join(j.get("keywords") or []),
    } for j in data]


def shine(term, cutoff, want=40):
    rows, page = [], 1
    while len(rows) < want:
        res = _get(f"https://www.shine.com/api/v2/search/simple/?q={quote(term.lower().replace(' ', '-'))}&loc=&page={page}")
        for j in res["results"]:
            posted = datetime.fromisoformat(j["jPDate"]) if j.get("jPDate") else None
            if posted and posted < cutoff:
                continue
            rows.append({
                "id": f"sh-{j['id']}", "site": "shine", "title": j.get("jJT"), "company": j.get("jCName"),
                "location": ", ".join(j.get("jLoc") or []),
                "job_url": f"https://www.shine.com/jobs/{j['jSlug']}" if j.get("jSlug") else None,
                "date_posted": posted.date() if posted else None,
                "experience_range": None if (j.get("jExp") or "0 Yrs").startswith("0 ") else j["jExp"].replace("Yrs", "years"),
                "description": j.get("jJD"), "skills": j.get("jKwd"),
            })
        if not res.get("next"):
            break
        page += 1
        time.sleep(PAGE_DELAY)
    return rows[:want]


# Search term -> Wellfound role slug. Unknown slugs redirect to a generic all-India page, so
# terms without a matching Wellfound role are skipped.
WELLFOUND_ROLES = {
    "Data Engineer": "data-engineer",
    "Python Developer": "python-developer",
    "Backend Engineer Python": "backend-engineer",
    "ETL Developer": "etl-developer",
}


def wellfound(term, cutoff, want=None):
    # Role pages are server-rendered; the job data sits in __NEXT_DATA__'s Apollo cache.
    slug = WELLFOUND_ROLES.get(term)
    if not slug:
        return []
    r = requests.get(f"https://wellfound.com/role/l/{slug}/india", impersonate="chrome", timeout=25)
    r.raise_for_status()
    if "/role/" not in r.url:  # redirected to the generic location page
        return []
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
    apollo = json.loads(m.group(1))["props"]["pageProps"]["apolloState"]["data"]
    company_of = {
        ref["__ref"]: v.get("name")
        for v in apollo.values() if v.get("__typename") == "StartupResult"
        for ref in v.get("highlightedJobListings") or []
    }
    rows = []
    for key, j in apollo.items():
        if j.get("__typename") != "JobListingSearchResult":
            continue
        posted = datetime.fromtimestamp(j["liveStartAt"]) if j.get("liveStartAt") else None
        if posted and posted < cutoff:
            continue
        rows.append({
            "id": f"wf-{j['id']}", "site": "wellfound", "title": j.get("title"), "company": company_of.get(key),
            "location": ", ".join(j.get("locationNames") or []),
            "job_url": f"https://wellfound.com/jobs/{j['id']}-{j.get('slug', '')}",
            "date_posted": posted.date() if posted else None,
            "experience_range": _exp_range(j.get("yearsExperienceMin"), j.get("yearsExperienceMax")),
            "is_remote": bool(j.get("remote")), "job_type": j.get("jobType"),
            "description": j.get("description"),
        })
    return rows


FETCHERS = {"foundit": foundit, "hirist": hirist, "instahyre": instahyre, "shine": shine, "wellfound": wellfound}


def fetch_all(term, hours_old, sites=FETCHERS):
    """Run every fetcher for one search term; one site failing doesn't stop the others."""
    cutoff = datetime.now() - timedelta(hours=hours_old)
    rows = []
    for name in sites:
        try:
            got = FETCHERS[name](term, cutoff)
            print(f"{term!r:35} {name:10} -> {len(got)}", flush=True)
            rows += got
        except Exception as e:
            print(f"{term!r:35} {name:10} !! {type(e).__name__}: {str(e)[:120]}", flush=True)
        time.sleep(PAGE_DELAY)
    return rows
