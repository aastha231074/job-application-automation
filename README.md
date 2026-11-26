# Job application automation

Crawls Indian job boards for roles that match a resume, scores and de-duplicates them in SQLite,
applies on boards with a simple apply flow, and drafts recruiter emails for your approval.

## Setup

```sh
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp profile.example.json profile.json   # your name, notice period, CTC, pitch lines
python hirist/record.py login          # once per site, to sign in to its browser profile
```

Put your resume PDF in the repo root and name it in `profile.json`. The apply scripts use your installed
Google Chrome.

## Daily flow

```sh
python scrape_jobs.py           # crawl all sources into jobs.db
python scrape_jobs.py --deep    # wider crawl
python contacts.py              # collect recruiter emails published in listings

python hirist/apply.py list 20          # also naukri/, instahyre/, foundit/
python hirist/apply.py run JOB_ID ...   # at most 5 per run, with pauses

python gmail/mailer.py draft    # recruiter emails; nothing is sent until you approve
python gmail/mailer.py show
python gmail/mailer.py approve ID ... && python gmail/mailer.py send
```

| Source | Crawled | Applied |
|---|---|---|
| Hirist, Naukri, Instahyre | yes | yes |
| Foundit | yes | Quick Apply jobs only |
| LinkedIn, Indeed, Glassdoor, Shine, Wellfound | yes | no |

## How applying works

Each site's `apply.py` replays a flow recorded by hand with `python <site>/record.py apply`
(see `recorder.py`). Every site runs in normal Chrome with its own logged-in profile (`.<site>-profile`).
When a site shows a CAPTCHA, the script waits for you to solve it.

Screening answers are kept in an answer bank (`hirist/screening.py set "Question" "Answer"`) and
reused across sites. When a form asks something new, the job is held back until you answer it.

## Recruiter emails

`gmail/mailer.py` uses the Gmail API (send + read-only). Create an OAuth client of type "Desktop app",
save it as `gmail/credentials.json`, then run `python gmail/mailer.py auth`.
It only writes to addresses published in the listing, sends at most 15 emails a day,
and sends one follow-up in the same thread after 7 days if there's no reply.

## Not in the repo

`.gitignore` keeps out `jobs.db`, `profile.json`, resumes, Gmail credentials and tokens,
browser profiles, recordings and debug dumps.
