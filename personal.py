"""Personal details used in recruiter emails, LinkedIn notes and screening answers.

They live in profile.json (gitignored) so the code can be shared without them.
To start: cp profile.example.json profile.json, then fill it in.
"""
import json
import re
from pathlib import Path

PATH = Path(__file__).resolve().with_name("profile.json")
if not PATH.exists():
    raise SystemExit(f"Missing {PATH}: copy profile.example.json to profile.json and fill it in.")
_p = json.loads(PATH.read_text())

NAME = _p["name"]
FIRST_NAME = NAME.split()[0]
LINKEDIN = _p["linkedin"]
LINKEDIN_PATH = re.sub(r"^https?://(www\.)?", "", LINKEDIN).rstrip("/")  # linkedin.com/in/<handle>
RESUME = PATH.parent / _p["resume"]
NOTICE_DAYS = _p["notice_days"]
CURRENT_CTC_LPA = _p["current_ctc_lpa"]
EXPECTED_CTC_LPA = _p["expected_ctc_lpa"]
HOME_CITIES = set(_p["home_cities"])
LOCATION_PREFERENCE = _p["location_preference"]
EMAIL_PITCH = _p["email_pitch"]
REFERRAL_PITCH = _p["referral_pitch"]
RECRUITER_PITCH = _p["recruiter_pitch"]
RECRUITER_LOCATION = _p["recruiter_location"]
HOOKS = [tuple(h) for h in _p["hooks"]]  # (pattern in the job description, sentence about your experience)
BASE_HOOK = _p["base_hook"]
