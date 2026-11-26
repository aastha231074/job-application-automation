"""Record a manual job application on a job site so it can be replayed by that site's apply.py.

  python recorder.py SITE login   # sign up / log in; nothing is recorded
  python recorder.py SITE apply   # apply to one job by hand; clicks, inputs and the site's network calls are recorded
  python recorder.py hirist screening JOB_ID [JOB_ID…]
                                  # open each job's screening form in turn; fill + submit it (or leave the page
                                  # to skip) and the next one opens. Everything is recorded.

SITE is one of SITES below. Each site has its own Chrome profile (.<site>-profile), separate from your
normal Chrome; sites marked "camoufox" need a local launcher (camoufox_launch.py) that isn't included here.
Close the browser window when you're done; the recording is written as you go.

Output: <site>/recordings/<timestamp>/
  events.jsonl   - UI events: navigations, clicks, field changes, file uploads, submits
  network.jsonl  - requests to the site's domains (cookie/authorization values and JWTs redacted)
"""
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
SITES = {
    "hirist": {"start": "https://www.hirist.tech/", "domain": re.compile(r"^https://([\w-]+\.)*hirist\.tech/"),
               "screening_url": "https://www.hirist.tech/job/{code}/screening"},
    "foundit": {"start": "https://www.foundit.in/", "domain": re.compile(r"^https://([\w-]+\.)*foundit\.in/")},
    "naukri": {"start": "https://www.naukri.com/", "domain": re.compile(r"^https://([\w-]+\.)*naukri\.com/")},
    "shine": {"start": "https://www.shine.com/", "domain": re.compile(r"^https://([\w-]+\.)*shine\.com/")},
    "instahyre": {"start": "https://www.instahyre.com/", "domain": re.compile(r"^https://([\w-]+\.)*instahyre\.com/")},
    # Indeed's own "Easily apply" form lives on smartapply.indeed.com; login on secure.indeed.com.
    "indeed": {"start": "https://in.indeed.com/", "domain": re.compile(r"^https://([\w-]+\.)*indeed\.com/"),
               "camoufox": True},
    # Only used to message existing connections (linkedin/referrals.py); `login` once, nothing is recorded.
    "linkedin": {"start": "https://www.linkedin.com/login", "domain": re.compile(r"^https://([\w-]+\.)*linkedin\.com/")},
    # Glassdoor "Easy Apply" runs through Indeed's apply flow (smartapply.indeed.com), so record both.
    "glassdoor": {"start": "https://www.glassdoor.co.in/", "domain": re.compile(r"^https://([\w-]+\.)*(glassdoor\.(co\.in|com)|indeed\.com)/")},
}
SKIP_RESOURCES = {"image", "font", "stylesheet", "media"}
SECRET_HEADERS = {"cookie", "set-cookie", "authorization", "x-auth-token", "x-access-token"}
JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")  # login tokens also travel in request/response bodies
MAX_BODY = 20_000

# Runs in every page: report user actions to Python through the __rec binding.
RECORDER_JS = r"""
(() => {
  if (window.__recInstalled) return; window.__recInstalled = true;
  const css = el => {
    const parts = [];
    for (let e = el; e && e.nodeType === 1 && parts.length < 5; e = e.parentElement) {
      let s = e.tagName.toLowerCase();
      if (e.id) { parts.unshift(s + '#' + e.id); break; }
      const cls = [...e.classList].filter(c => !/\d{3,}|^css-|^sc-/.test(c)).slice(0, 2);
      if (cls.length) s += '.' + cls.join('.');
      parts.unshift(s);
    }
    return parts.join(' > ');
  };
  const describe = el => ({
    tag: el.tagName.toLowerCase(), id: el.id || null, name: el.getAttribute('name'),
    type: el.getAttribute('type'), role: el.getAttribute('role'),
    aria: el.getAttribute('aria-label'), placeholder: el.getAttribute('placeholder'),
    text: (el.innerText || el.value || '').trim().replace(/\s+/g, ' ').slice(0, 100),
    css: css(el),
  });
  const send = (kind, el, extra) => { try { window.__rec({kind, url: location.href, el: el && describe(el), ...extra}); } catch (e) {} };
  document.addEventListener('click', e => {
    const el = e.target.closest('button,a,input,select,textarea,label,[role=button],[role=option],[role=checkbox],[role=radio],li') || e.target;
    send('click', el);
  }, true);
  document.addEventListener('change', e => {
    const el = e.target;
    if (el.type === 'file') return send('upload', el, {files: [...el.files].map(f => f.name)});
    const secret = el.type === 'password';
    send('change', el, {value: secret ? '<password>' : (el.type === 'checkbox' || el.type === 'radio') ? el.checked : el.value});
  }, true);
  document.addEventListener('submit', e => send('submit', e.target), true);
})();
"""


def redact_headers(headers: dict) -> dict:
    out = {}
    for k, v in headers.items():
        if k.lower() in SECRET_HEADERS:
            scheme = v.split(" ", 1)[0] if " " in v else ""
            out[k] = f"<redacted {scheme} len={len(v)}>".replace("  ", " ")
        else:
            out[k] = v
    return out


def profile_dir(site: str) -> Path:
    return HERE / (f".{site}-camoufox-profile" if SITES[site].get("camoufox") else f".{site}-profile")


def launch(p, site: str):
    if SITES[site].get("camoufox"):
        from camoufox_launch import launch_camoufox  # local only, not in the repo
        return launch_camoufox(p, profile_dir(site))
    return p.chromium.launch_persistent_context(
        profile_dir(site), channel="chrome", headless=False, no_viewport=True,
        args=["--disable-blink-features=AutomationControlled"],
    )


def main(site: str, mode: str, job_ids=()):
    cfg = SITES.get(site)
    if not cfg or mode not in ("login", "apply", "screening") or (mode == "screening" and (not job_ids or "screening_url" not in cfg)):
        sys.exit(__doc__)
    record = mode in ("apply", "screening")
    out_dir = HERE / site / "recordings" / datetime.now().strftime("%Y%m%d-%H%M%S")
    if record:
        out_dir.mkdir(parents=True)
        events_f = open(out_dir / "events.jsonl", "a", buffering=1)
        net_f = open(out_dir / "network.jsonl", "a", buffering=1)

    def log(f, obj):
        f.write(json.dumps({"t": datetime.now().isoformat(timespec="milliseconds"), **obj}, default=str) + "\n")

    with sync_playwright() as p:
        ctx = launch(p, site)
        if record:
            ctx.expose_binding("__rec", lambda source, ev: log(events_f, ev))
            ctx.add_init_script(RECORDER_JS)

            def on_nav(frame):
                if frame == frame.page.main_frame:
                    log(events_f, {"kind": "navigate", "url": frame.url})

            def on_page(page):
                page.on("framenavigated", on_nav)

            def on_response(resp):
                req = resp.request
                if not cfg["domain"].match(req.url) or req.resource_type in SKIP_RESOURCES:
                    return
                entry = {"method": req.method, "url": req.url, "type": req.resource_type, "status": resp.status,
                         "req_headers": redact_headers(req.headers), "post_data": JWT.sub("<redacted jwt>", req.post_data or "")}
                if req.resource_type in ("xhr", "fetch"):
                    try:
                        entry["resp_body"] = JWT.sub("<redacted jwt>", resp.text()[:MAX_BODY])
                    except Exception:
                        pass
                log(net_f, entry)

            ctx.on("page", on_page)
            ctx.on("response", on_response)
            for pg in ctx.pages:
                on_page(pg)

        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        if record:
            print(f"Recording to {out_dir}", flush=True)
        if mode == "screening":
            try:
                for i, jid in enumerate(job_ids, 1):
                    code = jid.removeprefix("hr-")
                    log(events_f, {"kind": "job_start", "job_id": jid})
                    page.goto(cfg["screening_url"].format(code=code))
                    print(f"[{i}/{len(job_ids)}] {jid}: fill and submit (or leave the page to skip)", flush=True)
                    page.wait_for_url(lambda u: f"/job/{code}/screening" not in u, timeout=0)
                    log(events_f, {"kind": "job_end", "job_id": jid, "url": page.url})
                    print(f"    left form -> {page.url}", flush=True)
                    page.wait_for_timeout(4000)  # let post-submit calls land in the log
                print("All forms done. Close the window.", flush=True)
            except Exception as e:  # window closed early
                print(f"Stopped: {type(e).__name__}", flush=True)
        else:
            page.goto(cfg["start"])
            print(f"{mode}: browser open. Close the window when you're done.", flush=True)
        try:
            ctx.wait_for_event("close", timeout=0)
        except Exception:
            pass
    print("Browser closed.", flush=True)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "", sys.argv[2] if len(sys.argv) > 2 else "", sys.argv[3:])
