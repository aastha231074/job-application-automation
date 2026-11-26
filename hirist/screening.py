"""Hirist screening questions: capture them per job and keep a reusable answer bank in jobs.db.

Screening forms appear after clicking Apply (/job/<id>/screening, "Submit a Form"); the application
isn't complete until the form is submitted. The page loads its questions from
  GET assessmentapi.hirist.tech/v1/questionnaire?associationPublished=<jobId>&invocation=1&seeker=<userId>
and each question has an id, text, type (4 = short text, 5 = long text, others have answerOptions)
and a mandatory flag.

Answers are keyed by Hirist's question identifier when it has one (notice_period, current_salary, …),
else by canonical rules / normalized text, so "Notice Period" asked by any recruiter reuses the same
answer. Choice questions (type 2/3) store the chosen option's text; number fields (type 7) use the first
number in the stored answer.

  python hirist/screening.py capture JOB_ID [JOB_ID…]   # open screening pages, store their questions (no submit)
  python hirist/screening.py unanswered                 # questions with no stored answer
  python hirist/screening.py answers                    # the answer bank
  python hirist/screening.py set "QUESTION" "ANSWER"    # add/replace an answer
  python hirist/screening.py learn RECORDING_DIR        # import answers you submitted while recording
"""
import difflib
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import personal as me  # noqa: E402  (profile.json: notice period, home cities)

HERE = Path(__file__).resolve().parent
PROFILE = HERE.parent / ".hirist-profile"
DB_PATH = HERE.parent / "jobs.db"
QUESTIONNAIRE_API = "assessmentapi.hirist.tech/v1/questionnaire"
FUZZY_MATCH = 0.92  # difflib ratio needed to reuse an answer for a slightly different wording

SCHEMA = """
CREATE TABLE IF NOT EXISTS screening_questions (
    question_id TEXT NOT NULL,             -- Hirist question _id
    job_id      TEXT NOT NULL REFERENCES jobs(id),
    position    INTEGER NOT NULL,          -- order on the form
    question    TEXT NOT NULL,
    qtype       INTEGER,                   -- 4 short text, 5 long text, others = choice
    options     TEXT,                      -- JSON list for choice questions
    mandatory   INTEGER,
    identifier  TEXT,                      -- Hirist's predefined-question tag (notice_period, skill, …)
    norm_key    TEXT NOT NULL,
    seen_at     TEXT NOT NULL,
    PRIMARY KEY (job_id, question_id)
);
CREATE INDEX IF NOT EXISTS idx_sq_norm ON screening_questions(norm_key);

CREATE TABLE IF NOT EXISTS screening_answers (
    norm_key   TEXT PRIMARY KEY,
    question   TEXT NOT NULL,              -- a representative wording
    answer     TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    choice     TEXT                        -- preferred option text for choice questions, e.g. "2 months"
);
"""
HOME_CITIES = me.HOME_CITIES
YES_NO = {"yes": "yes", "y": "yes", "true": "yes", "no": "no", "n": "no", "false": "no"}


def connect():
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    for table, col in (("screening_questions", "identifier TEXT"), ("screening_answers", "choice TEXT")):
        if col.split()[0] not in [r[1] for r in con.execute(f"PRAGMA table_info({table})")]:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col}")  # DBs created before the column existed
    return con


# Recruiters word common questions differently; these map variants onto one shared answer.
# Order matters: the combined CTC question must be checked before the single ones.
CANONICAL = [
    (r"\bcurrent\b.*\bctc\b.*\bexpected\b|\bexpected\b.*\bctc\b.*\bcurrent\b", "@ctc_current_and_expected"),
    (r"\bexpected (\w+ )?(ctc|salary|compensation|package)\b|\bsalary (are )?you expecting\b", "@ctc_expected"),
    (r"\bcurrent (\w+ )?(ctc|salary|compensation|package)\b|\bcctc\b", "@ctc_current"),
    # "Are you serving notice?" is a yes/no about status, not the notice period itself; check it first.
    (r"\b(are you )?(currently )?serving (your |the |a )?notice( period)?\b", "@serving_notice"),
    (r"\bnotice period\b|\bearliest joining\b|\bhow soon can you join\b", "@notice_period"),
    (r"\bcurrent (location|city)\b|\bwhere are you (currently )?(based|located)\b", "@current_location"),
    (r"\bhome ?town\b|\bnative (place|city)\b", "@home_town"),
    (r"\b10th\b.*\b12th\b.*\bgrad", "@percent_all"),
    (r"\b(10th|10 percent|class 10|class x|ssc|matriculation)\b", "@percent_10th"),
    (r"\b(12th|12 percent|class 12|class xii|hsc)\b", "@percent_12th"),
    (r"\b(total|overall|it industry|professional|work) (years of )?(professional |it |work )?experience\b"
     r"|^how many years of (it industry |work |professional )?experience do you (currently )?have( in years)?$"
     r"|^(total )?years of experience$", "@total_experience"),
    (r"\b(which|what) domains?\b.*\b(projects?|programs?|worked)\b", "@project_domain"),
    (r"\b(project|delivery|development) methodolog(y|ies)\b|\bmethodolog(y|ies) (do|have) you\b", "@methodology"),
    (r"\blinked ?in\b.*\b(url|link|profile|id)\b|\b(url|link|profile)\b.*\blinked ?in\b", "@linkedin"),
    (r"\bex (\w+ )?employee\b|\bformer (\w+ )?employee\b|\bpreviously (worked|employed) (with|at|in)\b", "@ex_employee"),
]

# "Years of experience in X (and Y)" questions are keyed by the set of technologies they name, so
# wording and order don't matter: "Python and FastAPI?" == "FastAPI & Python experience (years)".
# Checked in order; each match is removed before the next, so "react js" is React, not React + JavaScript.
EXPERIENCE_Q = re.compile(r"\b(years?|yrs|experience|exp)\b")
TECHS = [
    (r"\bspring( ?boot)?\b", "spring"),
    (r"\breact( ?js)?\b", "react"),
    (r"\bnode( ?js)?\b", "node"),
    (r"\bfast ?api\b", "fastapi"),
    (r"\b(javascript|js)\b", "javascript"),
    (r"\bjava\b", "java"),
    (r"\bkotlin\b", "kotlin"),
    (r"\bpython\b", "python"),
    (r"\bdjango\b", "django"),
    (r"\bflask\b", "flask"),
    (r"\b(pyspark|py spark)\b", "pyspark"),
    (r"\blang ?chain\b", "langchain"),
    (r"\blang ?fuse\b", "langfuse"),
    (r"\bhugging ?face\b", "huggingface"),
    (r"\bhaystack\b", "haystack"),
    (r"\bollama\b", "ollama"),
    (r"\bagentic( ai)?\b|\bai agents?\b", "agentic_ai"),
    (r"\bgen(erative)? ?ai\b|\bllms?\b", "genai"),
    (r"\bmachine learning\b|\bml\b", "machine_learning"),
    (r"\bazure devops\b", "azure_devops"),
    (r"\bdevops\b", "devops"),
    (r"\bairflow\b", "airflow"),
    (r"\bsnowflake\b", "snowflake"),
    (r"\bdata ?bricks\b", "databricks"),
    (r"\b(postgres|postgresql)\b", "postgresql"),
    (r"\b(sql|mysql)\b", "sql"),
    (r"\bkafka\b", "kafka"),
    (r"\b(aws|amazon web services)\b", "aws"),
    (r"\bdocker\b", "docker"),
    (r"\bdata engineer(ing)?\b", "data_engineering"),
    (r"\bbig ?query\b", "bigquery"),
    (r"\b(gcp|google cloud( platform)?)\b", "gcp"),
]


def tech_key(q: str):
    # yes/no questions ("Do you have experience with AWS?") aren't "how many years" questions
    if not EXPERIENCE_Q.search(q) or re.match(r"(do|does|are|have|has|is|can|will|would) you\b", q):
        return None
    found = set()
    for pattern, name in TECHS:
        if re.search(pattern, q):
            found.add(name)
            q = re.sub(pattern, " ", q)
    return "@years:" + "+".join(sorted(found)) if found else None


IDENTIFIER_KEYS = {"notice_period": "@notice_period", "current_salary": "@ctc_current",
                   "expected_salary": "@ctc_expected"}


def norm(question: str, identifier: str = None) -> str:
    q = question.lower().replace("%", " percent ").replace("&", " and ")
    q = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", q)).strip()
    if identifier in IDENTIFIER_KEYS:
        return IDENTIFIER_KEYS[identifier]
    # "Are you residing in <city> or willing to relocate to <city>?" / "Willing to relocate to <city>?"
    if re.search(r"\b(residing|living|based|located|staying) in \w[\w ]* or (are you )?willing to relocate\b", q) \
            or re.fullmatch(r"(are you )?(willing|open|ready) to relocate to \w[\w ]*", q):
        return "@relocate_to_city"
    # Indeed: "Will you be able to reliably commute or relocate to <city>, <state> for this job?"
    m = re.search(r"\bcommute or relocate to ([a-z ]+?)(?: for this job)?$", q)
    if m:
        return f"@commute_or_relocate:{m.group(1).strip()}"
    m = re.search(r"\b(?:living|based|located|staying) in ([a-z ]+?)$", q)
    if identifier == "location" or m:
        return f"@living_in:{m.group(1).strip() if m else q}"
    m = re.search(r"\b(can|could|will) you (be able to )?join (us )?(immediately|within (\d+)(?: ?(?:to|-) ?(\d+))? ?(days?|weeks?|months?)|in (\d+)(?: (?:to )?(\d+))? ?(days?|weeks?|months?))\b", q)
    if m:
        if m.group(4) == "immediately":
            days = 0
        else:
            hi = m.group(6) or m.group(5) or m.group(9) or m.group(8)
            unit = m.group(7) or m.group(10) or "days"
            days = int(hi) * (30 if unit.startswith("month") else 7 if unit.startswith("week") else 1)
        return f"@join_within:{days}"
    for pattern, key in CANONICAL:
        if re.search(pattern, q):
            return key
    return tech_key(q) or q


def parse_questionnaire(payload: dict) -> list[dict]:
    """Flatten the questionnaire API response into an ordered list of questions."""
    out = []
    for form in payload.get("data") or []:
        for section in form.get("sections") or []:
            ident = {q["id"]: q.get("identifier") for q in section.get("questions") or []}
            for q in section.get("detailedQuestions") or []:
                out.append({
                    "question_id": q["_id"], "question": q["question"].strip(), "qtype": q.get("type"),
                    "options": [o for o in q.get("answerOptions") or [] if o.strip()] or None,
                    "mandatory": bool(q.get("mandatory")), "identifier": ident.get(q["_id"]),
                })
    return out


def save_questions(con, job_id: str, questions: list[dict]):
    now = datetime.now().isoformat(timespec="seconds")
    for pos, q in enumerate(questions):
        con.execute(
            "INSERT OR REPLACE INTO screening_questions "
            "(question_id, job_id, position, question, qtype, options, mandatory, identifier, norm_key, seen_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (q["question_id"], job_id, pos, q["question"], q["qtype"], json.dumps(q["options"]) if q["options"] else None,
             int(q["mandatory"]), q.get("identifier"), norm(q["question"], q.get("identifier")), now),
        )


def _stored(con, question: str, identifier=None):
    """(answer, choice) stored for a question: exact key, else a very close wording; or None."""
    key = norm(question, identifier)
    m = re.fullmatch(r"@join_within:(\d+)", key)
    if m:  # "Can you join immediately / in 15-20 days?" -> only if that's at least the notice period
        ans = "Yes" if int(m.group(1)) >= NOTICE_DAYS else "No"
        return ans, ans
    if key == "@relocate_to_city":  # open to relocating anywhere in India
        return "Yes", "Yes"
    if key.startswith("@commute_or_relocate:"):  # Indeed's choice wording; open to relocating anywhere in India
        place = key.split(":", 1)[1]
        ans = ("Yes, I can make the commute" if any(c in place for c in HOME_CITIES)
               else "Yes, I am planning to relocate")
        return ans, ans
    if key.startswith("@living_in:"):  # "Are you currently living in <city>?"
        ans = "Yes" if key.split(":", 1)[1] in HOME_CITIES else "No"
        return ans, ans
    q = "SELECT answer, choice FROM screening_answers WHERE norm_key = ?"
    row = con.execute(q, (key,)).fetchone()
    if not row and not key.startswith("@"):
        keys = [r[0] for r in con.execute("SELECT norm_key FROM screening_answers WHERE norm_key NOT LIKE '@%'")]
        close = difflib.get_close_matches(key, keys, n=1, cutoff=FUZZY_MATCH)
        row = con.execute(q, (close[0],)).fetchone() if close else None
    return row


def lookup(con, question: str, identifier=None):
    """Stored text answer for a question, or None."""
    row = _stored(con, question, identifier)
    return row[0] if row else None


def first_number(text):
    m = re.search(r"\d+(?:\.\d+)?|\.\d+", str(text or ""))
    return float(m.group()) if m else None


def _opt(o):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", str(o).lower())).strip()


PLAIN_AMOUNT = re.compile(r"\d+(\.\d+)?\s*(years?|yrs?|lpa|lacs?|lakhs?|days?|months?|%)?", re.I)
NOTICE_DAYS = me.NOTICE_DAYS


def _notice_option(options, days):
    """Pick the notice-period option whose range contains `days`, or None if none does."""
    for o in options:
        t = _opt(o)
        nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", t)]
        unit = 30 if "month" in t else 1
        if "immediate" in t or "serving" in t:
            lo, hi = 0, 0
        elif re.search(r"\b(more than|above|over|beyond)\b", t) and nums:
            lo, hi = nums[0] * unit + 1, float("inf")
        elif len(nums) >= 2:
            lo, hi = nums[0] * unit, nums[1] * unit
        elif nums:
            lo = hi = nums[0] * unit
        else:
            continue
        if lo <= days <= hi:
            return o
    return None


def _range_option(options, n):
    """The option whose range ("1-3 years", "3+ years", "<2 years", "No experience") contains n."""
    num = r"(\d+(?:\.\d+)?)"
    loose = None
    for o in options:
        t = str(o).lower()
        if m := re.search(num + r"\s*(?:-|to)\s*" + num, t):
            lo, hi = float(m[1]), float(m[2])
            if lo <= n < hi:
                return o
            if lo <= n <= hi and loose is None:
                loose = o
        elif m := re.search(num + r"\s*\+|(?:more than|over|>)\s*" + num, t):
            if n >= float(m[1] or m[2]):
                return o
        elif m := re.search(r"(?:less than|under|<)\s*" + num, t):
            if n < float(m[1]):
                return o
        elif re.search(r"\bno experience\b|\bfresher\b|^none$", t) and n == 0:
            return o
    return loose


def resolve(con, q: dict):
    """What to put in this form field: {'text': …} | {'number': …} | {'option': <option text>} | None."""
    row = _stored(con, q["question"], q.get("identifier"))
    if not row:
        return None
    answer, choice = row
    if q["qtype"] in (4, 5):
        return {"text": answer}
    if q["qtype"] == 7:
        # Only a plain amount ("2.6 years", "10 LPA", "60") may go in a number field; never pull a number
        # out of prose ("…99.63% accuracy…" would become 99.63 years).
        if not PLAIN_AMOUNT.fullmatch(str(answer).strip()):
            return None
        return {"number": first_number(answer)}
    options = q.get("options") or []
    key = norm(q["question"], q.get("identifier"))
    if key == "@notice_period":
        o = _notice_option(options, NOTICE_DAYS)
        if o:
            return {"option": o}
    n = first_number(answer) if PLAIN_AMOUNT.fullmatch(str(answer).strip()) else None
    numeric = [(first_number(o), o) for o in options if re.fullmatch(r"\s*\d+(\.\d+)?\s*", str(o))]
    if n is not None and numeric and len(numeric) == len(options):
        fit = [(v, o) for v, o in numeric if v <= n]  # highest option not above the real number
        if fit:
            return {"option": max(fit)[1]}
    if n is not None and (o := _range_option(options, n)):
        return {"option": o}
    for want in (choice, answer):
        if not want:
            continue
        for o in options:  # exact option text
            if _opt(o) == _opt(want):
                return {"option": o}
        yn = YES_NO.get(_opt(want).split(" ")[0])
        if yn:
            for o in options:
                if _opt(o) == yn:
                    return {"option": o}
    if key in ("@current_location", "@home_town") and answer:
        # A city list that doesn't include where the candidate lives: pick the option naming the city
        # ("Chandigarh / Mohali"), else the honest catch-all ("None of above", "Other"). Never a wrong city.
        for o in options:
            if _opt(answer) in _opt(o):
                return {"option": o}
        for o in options:
            if re.fullmatch(r"(none( of (the )?above)?|others?( city| location)?)", _opt(o)):
                return {"option": o}
    return None  # stored answer isn't one of this form's options: leave it to a human


def capture(job_ids):
    """Open each job's screening page and store its questions. Never fills or submits anything."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            PROFILE, channel="chrome", headless=False, no_viewport=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        for jid in job_ids:
            code = jid.removeprefix("hr-")
            try:
                with page.expect_response(lambda r: QUESTIONNAIRE_API in r.url, timeout=20000) as info:
                    page.goto(f"https://www.hirist.tech/job/{code}/screening", wait_until="domcontentloaded")
                questions = parse_questionnaire(info.value.json())
            except Exception as e:
                print(f"{jid}: no questionnaire ({type(e).__name__}); page is {page.url}")
                continue
            with connect() as con:
                save_questions(con, jid, questions)
                known = sum(lookup(con, q["question"]) is not None for q in questions)
            print(f"{jid}: {len(questions)} questions stored ({known} already answered in the bank)")
            page.wait_for_timeout(3000)
        ctx.close()


def unanswered():
    with connect() as con:
        rows = con.execute(
            """SELECT q.question, q.qtype, q.options, COUNT(DISTINCT q.job_id), GROUP_CONCAT(DISTINCT q.job_id)
               FROM screening_questions q GROUP BY q.norm_key ORDER BY COUNT(DISTINCT q.job_id) DESC""").fetchall()
        rows = [r for r in rows if lookup(con, r[0]) is None]
    for question, qtype, options, n, jobs in rows:
        opts = f" options={json.loads(options)}" if options else ""
        print(f"[{n} job(s): {jobs}] type={qtype}{opts}\n    {question!r}")
    if not rows:
        print("Every captured question has an answer.")


def answers():
    with connect() as con:
        for q, a, t in con.execute("SELECT question, answer, updated_at FROM screening_answers ORDER BY question"):
            print(f"{q!r:60} -> {a!r}  ({t[:10]})")


def set_answer(question, answer, choice=None, identifier=None, con=None, quiet=False):
    def write(c):
        key = norm(question, identifier)
        old = c.execute("SELECT choice FROM screening_answers WHERE norm_key = ?", (key,)).fetchone()
        c.execute("INSERT OR REPLACE INTO screening_answers (norm_key, question, answer, updated_at, choice) "
                  "VALUES (?,?,?,?,?)", (key, question.strip(), answer, datetime.now().isoformat(timespec="seconds"),
                                         choice if choice is not None else (old[0] if old else None)))
    if con:
        write(con)
    else:
        with connect() as c:
            write(c)
    if not quiet:
        print(f"saved: {' '.join(question.split())!r} -> {answer!r}" + (f" (choice {choice!r})" if choice else ""))


def learn(recording_dir):
    """Import the answers you submitted while recording (latest submission wins)."""
    rows = [json.loads(l) for l in open(Path(recording_dir) / "network.jsonl")]
    questions = {}
    for r in rows:
        if QUESTIONNAIRE_API in r["url"] and r.get("resp_body"):
            try:
                for q in parse_questionnaire(json.loads(r["resp_body"])):
                    questions[q["question_id"]] = q
            except ValueError:
                pass
    subs = [json.loads(r["post_data"]) for r in rows
            if r["method"] == "POST" and r["url"].endswith("/v1/questionResponse") and r.get("post_data")]
    n = 0
    with connect() as con:
        for sub in subs:
            jid = f"hr-{sub['associationPublished']}"
            for sec in sub["sections"]:
                for a in sec["questions"]:
                    q = questions.get(a["id"])
                    if not q or a.get("answer") in (None, ""):
                        continue
                    save_questions(con, jid, [q]) if not con.execute(
                        "SELECT 1 FROM screening_questions WHERE job_id=? AND question_id=?", (jid, q["question_id"])
                    ).fetchone() else None
                    ident, val = q.get("identifier"), a["answer"]
                    if norm(q["question"], ident).startswith("@living_in:"):
                        continue  # derived from HOME_CITIES
                    if q["qtype"] in (2, 3):
                        opts = q.get("options") or []
                        if q["qtype"] == 3:  # yes/no: Hirist sends 0 = Yes, 1 = No whatever the option order
                            picked = {0: "Yes", 1: "No"}.get(val)
                        else:  # multiple choice: index into answerOptions
                            picked = opts[val] if isinstance(val, int) and 0 <= val < len(opts) else None
                        if picked is None:
                            continue
                        prev = lookup(con, q["question"], ident)
                        set_answer(q["question"], prev if prev and q["qtype"] == 2 else picked, choice=picked,
                                   identifier=ident, con=con, quiet=True)
                    elif q["qtype"] == 7:
                        prev = lookup(con, q["question"], ident)
                        if prev is None or first_number(prev) != float(val):  # keep "10 LPA" if it already says 10
                            unit = " years" if ident == "skill" or norm(q["question"], ident).startswith("@years") else ""
                            set_answer(q["question"], f"{val:g}{unit}", identifier=ident, con=con, quiet=True)
                    else:
                        set_answer(q["question"], str(val).strip().replace("Chandigrah", "Chandigarh"),
                                   identifier=ident, con=con, quiet=True)
                    n += 1
    print(f"learned {n} answers from {len(subs)} submitted forms")


if __name__ == "__main__":
    cmd, args = (sys.argv[1], sys.argv[2:]) if len(sys.argv) > 1 else ("", [])
    if cmd == "capture" and args:
        capture(args)
    elif cmd == "unanswered":
        unanswered()
    elif cmd == "answers":
        answers()
    elif cmd == "set" and len(args) == 2:
        set_answer(*args)
    elif cmd == "learn" and len(args) == 1:
        learn(args[0])
    else:
        sys.exit(__doc__)
