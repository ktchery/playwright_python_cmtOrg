"""Passive security observations of thecmt.org. Observe only: no attacks of any kind.

WHAT THIS DOES
Loads the pages the suite already visits, plus /robots.txt and /sitemap.xml, exactly once
each, and reads what came back: response headers, cookie flags, the loaded resources, the
DOM. Every check is a named test that RECORDS pass / finding / not applicable / error into
security_report.md. None of them asserts on the site, so a finding never fails a run.

HARD LIMITS, enforced in code by RequestBudget rather than left to good intentions
- Only GET and HEAD, and only to: the five pages the UI suite visits, the plain-http
  home page (to see the redirect), /robots.txt and /sitemap.xml. One TLS handshake reads
  the certificate. Anything else raises before it is sent.
- One request per URL per run, at most 30 in total, at least one second apart.
- No fuzzing, no payloads, no path guessing, no port scans, no login attempts, no form
  submissions (forms are read from the DOM and never touched), no load.
Each page load counts as one request. The browser then fetches the same images, scripts
and styles any visitor's browser fetches; nothing extra is requested.

WHO CAN FIX WHAT
thecmt.org is a hosted Squarespace site. The owner cannot set arbitrary response headers
or cookie flags; Squarespace controls those. Each finding says whether it is a settings or
content change the owner can make, or a platform behaviour only Squarespace can change.
"""

import functools
import re
import socket
import ssl
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import requests

from test_page_classes import AuditoriumPage, ContactPage, HomePage, MumfordHallPage, RailtonHallPage

pytestmark = pytest.mark.security_passive

HOST = "thecmt.org"
SITE = f"https://{HOST}"
REPORT_PATH = Path(__file__).resolve().parent / "security_report.md"

# The pages the UI suite visits, taken from the page objects rather than re-typed.
PAGES = [
    ("home", HomePage.HOME_URL),
    ("auditorium", AuditoriumPage.AUDITORIUM_URL),
    ("railton", RailtonHallPage.RAILTON_HALL_URL),
    ("mumford", MumfordHallPage.MUMFORD_HALL_URL),
    ("contact", ContactPage.CONTACT_URL),
]
HTTP_HOME = f"http://{HOST}/"
ROBOTS_URL = f"{SITE}/robots.txt"
SITEMAP_URL = f"{SITE}/sitemap.xml"
TLS_TARGET = f"tls://{HOST}:443"
ALLOWED_TARGETS = {url for _, url in PAGES} | {HTTP_HOME, ROBOTS_URL, SITEMAP_URL, TLS_TARGET}

MAX_REQUESTS = 30
MIN_INTERVAL_SECONDS = 1.0
TIMEOUT_SECONDS = 15
HSTS_MIN_MAX_AGE = 15552000  # 180 days, the floor most guidance recommends

PASS, FINDING, NA, ERROR = "pass", "finding", "not applicable", "error"
HIGH, MEDIUM, LOW = "High", "Medium", "Low"

OWNER_SETTINGS = "Site owner: Squarespace settings"
OWNER_CONTENT = "Site owner: page content or Code Injection"
PLATFORM = "Platform only: Squarespace"
EMBED = "Third party: the embedded service, or the owner by removing the embed"


# --------------------------------------------------------------------------- budget

class RequestBudget:
    """The guard on every request this module makes. Refuses rather than trusts."""

    def __init__(self, allowed=ALLOWED_TARGETS, limit=MAX_REQUESTS, interval=MIN_INTERVAL_SECONDS):
        self.allowed, self.limit, self.interval = set(allowed), limit, interval
        self.log = []
        self._last = None

    def spend(self, target, method="GET"):
        if method not in ("GET", "HEAD", "TLS"):
            raise RuntimeError(f"passive checks may only GET or HEAD, not {method}")
        if target not in self.allowed:
            raise RuntimeError(f"{target} is not on the passive allow-list")
        if any(t == target for _, t, _ in self.log):
            raise RuntimeError(f"{target} was already requested this run")
        if len(self.log) >= self.limit:
            raise RuntimeError(f"request budget of {self.limit} exhausted")
        if self._last is not None:
            time.sleep(max(0.0, self.interval - (time.monotonic() - self._last)))
        self._last = time.monotonic()
        self.log.append((method, target, datetime.now(timezone.utc).strftime("%H:%M:%S")))


# --------------------------------------------------------------------------- observation

DOM_SCRIPT = """() => {
  const attr = (el, n) => el.getAttribute(n);
  const all = (sel, fn) => Array.from(document.querySelectorAll(sel)).map(fn);
  const captcha = 'iframe[src*="recaptcha"], iframe[src*="hcaptcha"], .g-recaptcha, ' +
                  '[class*="hcaptcha"], [class*="turnstile"]';
  return {
    scripts: all('script[src]', s => ({src: s.src, integrity: attr(s, 'integrity')})),
    styles: all('link[rel~="stylesheet"][href]', l => ({src: l.href, integrity: attr(l, 'integrity')})),
    images: all('img', i => ({src: attr(i, 'src'), dataSrc: attr(i, 'data-src')})),
    iframes: all('iframe[src]', f => ({src: attr(f, 'src')})),
    media: all('video[src], audio[src], source[src]', m => ({src: attr(m, 'src')})),
    pageCaptcha: !!document.querySelector(captcha + ', script[src*="recaptcha"], script[src*="hcaptcha"]'),
    forms: all('form', f => ({
      action: attr(f, 'action'), resolved: f.action,
      method: (attr(f, 'method') || 'get').toLowerCase(),
      captcha: !!f.querySelector(captcha),
      inputs: Array.from(f.querySelectorAll('input, textarea, select')).map(i => ({
        name: i.name || '', type: (i.type || i.tagName).toLowerCase(),
        autocomplete: attr(i, 'autocomplete'), tabindex: attr(i, 'tabindex'),
      })),
    })),
  };
}"""


@dataclass
class PageObservation:
    label: str
    url: str
    status: int = None
    headers: dict = field(default_factory=dict)
    html: str = ""
    dom: dict = None
    requests: list = field(default_factory=list)          # (url, resource_type)
    console_errors: list = field(default_factory=list)
    header_cookies: list = field(default_factory=list)    # (name, flags)
    script_cookies: list = field(default_factory=list)    # (name, secure, same_site)
    error: str = None


@dataclass
class SiteObservations:
    budget: RequestBudget
    tls: dict = None
    http_redirect: dict = None
    pages: list = field(default_factory=list)
    robots: dict = None
    sitemap: dict = None


def observe_tls(budget):
    budget.spend(TLS_TARGET, "TLS")
    try:
        context = ssl.create_default_context()
        with socket.create_connection((HOST, 443), timeout=TIMEOUT_SECONDS) as sock:
            with context.wrap_socket(sock, server_hostname=HOST) as tls:
                cert, version = tls.getpeercert(), tls.version()
    except ssl.SSLCertVerificationError as e:
        return {"valid": False, "reason": e.verify_message or str(e)}
    except OSError as e:
        return {"error": f"{type(e).__name__}: {e}"}
    expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), timezone.utc)
    issuer = dict(item for rdn in cert.get("issuer", ()) for item in rdn)
    return {
        "valid": True, "version": version, "expires": expires,
        "days_left": (expires - datetime.now(timezone.utc)).days,
        "issuer": issuer.get("organizationName") or issuer.get("commonName", "unknown"),
    }


def observe_get(budget, url, method="GET"):
    budget.spend(url, method)
    try:
        response = requests.request(method, url, allow_redirects=False, timeout=TIMEOUT_SECONDS)
    except requests.RequestException as e:
        return {"error": type(e).__name__}
    return {"status": response.status_code, "headers": dict(response.headers),
            "text": response.text if method == "GET" else ""}


def parse_set_cookie(value):
    parts = [p.strip() for p in value.split(";")]
    name = parts[0].split("=", 1)[0]  # the value after "=" is never kept
    flags = {}
    for p in parts[1:]:
        key, _, val = p.partition("=")
        flags[key.strip().lower()] = val.strip()
    return name, flags


def observe_page(budget, context, label, url, seen_cookies):
    obs = PageObservation(label, url)
    budget.spend(url)
    page = context.new_page()
    responses = []
    page.on("request", lambda r: obs.requests.append((r.url, r.resource_type)))
    page.on("response", lambda r: responses.append(r))
    page.on("console", lambda m: m.type == "error" and obs.console_errors.append(m.text))
    page.on("pageerror", lambda e: obs.console_errors.append(f"uncaught: {e}"))
    try:
        response = page.goto(url, wait_until="load", timeout=30000)
        obs.status, obs.headers = response.status, response.all_headers()
        if url == ContactPage.CONTACT_URL:
            # The form is rendered by React after load; wait for it, never touch it.
            try:
                page.wait_for_selector(ContactPage.FORM_READY, timeout=15000)
            except Exception:
                pass
        page.wait_for_timeout(1500)  # let late scripts and console errors arrive
        try:
            obs.html = response.text()
        except Exception:
            obs.html = page.content()
        obs.dom = page.evaluate(DOM_SCRIPT)

        for r in responses:
            if not (urlsplit(r.url).hostname or "").endswith(HOST):
                continue
            for h in r.headers_array():
                if h["name"].lower() != "set-cookie":
                    continue
                for line in h["value"].split("\n"):
                    name, flags = parse_set_cookie(line)
                    if name and name not in seen_cookies:
                        seen_cookies.add(name)
                        obs.header_cookies.append((name, flags))
        for c in context.cookies():
            if c["domain"].lstrip(".").endswith(HOST) and c["name"] not in seen_cookies:
                seen_cookies.add(c["name"])
                obs.script_cookies.append((c["name"], c["secure"], c.get("sameSite")))
    except Exception as e:
        obs.error = f"{type(e).__name__}: {str(e).splitlines()[0][:150]}"
    finally:
        page.close()
    return obs


@pytest.fixture(scope="module")
def site(playwright_instance):
    """Every request this module makes, made once, under the budget."""
    budget = RequestBudget()
    obs = SiteObservations(budget)
    obs.tls = observe_tls(budget)
    obs.http_redirect = observe_get(budget, HTTP_HOME, "HEAD")

    browser = playwright_instance.firefox.launch(headless=True)
    try:
        context = browser.new_context()
        seen_cookies = set()
        for label, url in PAGES:
            obs.pages.append(observe_page(budget, context, label, url, seen_cookies))
        context.close()
    finally:
        browser.close()

    obs.robots = observe_get(budget, ROBOTS_URL)
    obs.sitemap = observe_get(budget, SITEMAP_URL)
    return obs


# --------------------------------------------------------------------------- report

@dataclass
class Row:
    test: str
    page: str
    result: str
    detail: str
    severity: str = None
    fix: str = None
    why: str = None


class Report:
    def __init__(self):
        self.rows, self.descriptions = [], {}

    def add(self, test, page, result, detail, severity=None, fix=None, why=None):
        if result == FINDING and not (severity and fix and why):
            raise ValueError("a finding needs a severity, who can fix it, and why it matters")
        self.rows.append(Row(test, page, result, detail, severity, fix, why))

    def render(self, budget):
        cell = lambda s: str(s).replace("|", "\\|").replace("\n", " ")
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        out = [
            "# Passive security report: thecmt.org", "",
            f"Generated {now}. Observation only: plain GET/HEAD requests to pages the test suite "
            "already visits, plus /robots.txt and /sitemap.xml. No attacks, no form submissions, "
            "no path guessing. Findings are reported here and never fail the pipeline.", "",
            f"Requests made: **{len(budget.log) if budget else 0}** of a {MAX_REQUESTS} budget, "
            f"at least {MIN_INTERVAL_SECONDS:.0f}s apart, one per URL.", "",
            "| Test case | Page | Result | Detail |", "|---|---|---|---|",
        ]
        out += [f"| {cell(r.test)} | {cell(r.page)} | {cell(r.result)} | {cell(r.detail)} |"
                for r in self.rows]

        out += ["", "## Findings", ""]
        grouped = {}
        for r in self.rows:
            if r.result == FINDING:
                grouped.setdefault((r.severity, r.test, r.why, r.fix), []).append(r.page)
        if not grouped:
            out.append("No findings.")
        for severity in (HIGH, MEDIUM, LOW):
            items = [(k, v) for k, v in grouped.items() if k[0] == severity]
            if not items:
                continue
            out += [f"### {severity}", ""]
            for (_, test, why, fix), pages in items:
                out.append(f"- **{test}** ({', '.join(dict.fromkeys(pages))}): {why} "
                           f"_Who can fix: {fix}._")
            out.append("")

        out += ["## What each check does", ""]
        out += [f"- `{name}`: {desc}" for name, desc in self.descriptions.items()]
        if budget:
            out += ["", "## Request log", "", "| # | Method | Target | Time (UTC) |", "|---|---|---|---|"]
            out += [f"| {i} | {m} | {t} | {ts} |" for i, (m, t, ts) in enumerate(budget.log, 1)]
        return "\n".join(out) + "\n"


_site_for_report = {}


@pytest.fixture(scope="module")
def report():
    rep = Report()
    yield rep
    REPORT_PATH.write_text(rep.render(_site_for_report.get("budget")), encoding="utf-8")


@pytest.fixture
def rec(request, report, site):
    """Bind the current test's name and one-line description to the report."""
    _site_for_report["budget"] = site.budget
    report.descriptions[request.node.name] = (request.function.__doc__ or "").strip().splitlines()[0]
    return functools.partial(report.add, request.node.name)


def each_page(site, rec):
    """Yield the pages that loaded; record an error row for any that did not."""
    for p in site.pages:
        if p.error:
            rec(p.label, ERROR, f"page did not load: {p.error}")
        else:
            yield p


def host_of(url):
    return (urlsplit(url).hostname or "").lower()


def is_first_party(url):
    return host_of(url) == HOST or host_of(url).endswith("." + HOST)


# --------------------------------------------------------------------------- HTTPS

def test_http_redirects_to_https(site, rec):
    """http:// home page permanently redirects to https://, so no visitor is left on an unencrypted connection."""
    r = site.http_redirect
    if "error" in r:
        return rec("http://", ERROR, f"request failed: {r['error']}")
    location = r["headers"].get("Location", "")
    if r["status"] in (301, 308) and location.startswith("https://"):
        rec("http://", PASS, f"{r['status']} to {location}")
    elif r["status"] in (302, 307) and location.startswith("https://"):
        rec("http://", FINDING, f"temporary {r['status']} to {location}", LOW, PLATFORM,
            "The redirect is temporary, so browsers and search engines are not told to remember https.")
    else:
        rec("http://", FINDING, f"HTTP {r['status']}, Location {location or 'none'}", HIGH, OWNER_SETTINGS,
            "Plain http is served without moving visitors to https.")


def test_tls_certificate_valid(site, rec):
    """The TLS certificate verifies against the system trust store and is not close to expiry; an expired one takes the site offline for visitors."""
    t = site.tls
    if "error" in t:
        return rec("site", ERROR, f"handshake failed: {t['error']}")
    if not t["valid"]:
        return rec("site", FINDING, f"verification failed: {t['reason']}", HIGH, PLATFORM,
                   "Browsers will show a certificate warning instead of the site.")
    detail = (f"valid, issued by {t['issuer']}, {t['version']}, expires "
              f"{t['expires']:%Y-%m-%d} ({t['days_left']} days)")
    if t["days_left"] < 7:
        rec("site", FINDING, detail, HIGH, PLATFORM, "The certificate expires within a week and has not been renewed.")
    elif t["days_left"] < 14:
        rec("site", FINDING, detail, MEDIUM, PLATFORM,
            "The certificate is inside its renewal window and has not been renewed yet.")
    else:
        rec("site", PASS, detail)


def test_hsts_header(site, rec):
    """Strict-Transport-Security is sent with a long max-age, so browsers refuse to downgrade to http on later visits."""
    for p in each_page(site, rec):
        value = p.headers.get("strict-transport-security")
        if not value:
            rec(p.label, FINDING, "header absent", MEDIUM, OWNER_SETTINGS + " (SSL: HSTS Secure; inferred, not confirmed)",
                "Without HSTS a first request over http can be intercepted before the redirect.")
            continue
        m = re.search(r"max-age=(\d+)", value)
        age = int(m.group(1)) if m else 0
        detail = f"max-age={age} ({age // 86400} days)" + "".join(
            f", {flag}" for flag in ("includeSubDomains", "preload") if flag.lower() in value.lower())
        if age >= HSTS_MIN_MAX_AGE:
            rec(p.label, PASS, detail)
        elif age == 0:
            # max-age=0 is not a short HSTS: it tells browsers to forget any HSTS they had.
            rec(p.label, FINDING, detail + ", which switches HSTS off", MEDIUM,
                OWNER_SETTINGS + " (SSL: HSTS Secure; inferred, not confirmed)",
                "HSTS is sent but disabled, so a first request over http can be intercepted before the redirect.")
        else:
            rec(p.label, FINDING, detail, LOW, OWNER_SETTINGS + " (SSL: HSTS Secure; inferred, not confirmed)",
                "HSTS max-age is shorter than the usual 180-day minimum.")


# --------------------------------------------------------------------------- security headers

def test_content_security_policy(site, rec):
    """Content-Security-Policy is sent; it limits where scripts can load from, which blunts injected-script attacks."""
    for p in each_page(site, rec):
        value = p.headers.get("content-security-policy")
        report_only = p.headers.get("content-security-policy-report-only")
        if value:
            rec(p.label, PASS, value[:100] + ("..." if len(value) > 100 else ""))
        else:
            rec(p.label, FINDING, "absent" + (" (a report-only policy is sent)" if report_only else ""),
                MEDIUM, PLATFORM, "No CSP, so the browser will run a script from any origin the page includes.")


def test_x_content_type_options(site, rec):
    """X-Content-Type-Options is nosniff, so browsers do not reinterpret a file as a script."""
    for p in each_page(site, rec):
        value = p.headers.get("x-content-type-options", "")
        if value.lower() == "nosniff":
            rec(p.label, PASS, value)
        else:
            rec(p.label, FINDING, value or "absent", LOW, PLATFORM,
                "Browsers may MIME-sniff responses, a minor aid to content-injection attacks.")


def test_frame_protection(site, rec):
    """X-Frame-Options or CSP frame-ancestors is set, so another site cannot frame these pages for clickjacking."""
    for p in each_page(site, rec):
        xfo = p.headers.get("x-frame-options")
        ancestors = re.search(r"frame-ancestors[^;]*", p.headers.get("content-security-policy", ""))
        if xfo or ancestors:
            rec(p.label, PASS, ", ".join(x for x in (f"X-Frame-Options: {xfo}" if xfo else "",
                                                     ancestors.group(0) if ancestors else "") if x))
        else:
            rec(p.label, FINDING, "neither header present", MEDIUM, PLATFORM,
                "Any site can embed these pages in a frame, which enables clickjacking (mainly matters for the contact form).")


def test_referrer_policy(site, rec):
    """Referrer-Policy is set, controlling how much of the page URL is sent to other sites."""
    for p in each_page(site, rec):
        value = p.headers.get("referrer-policy")
        if value:
            rec(p.label, PASS, value)
        else:
            rec(p.label, FINDING, "absent (browser default applies)", LOW, PLATFORM,
                "Modern browsers default to strict-origin-when-cross-origin, so the exposure is small.")


def test_permissions_policy(site, rec):
    """Permissions-Policy is set, restricting which browser features (camera, location) embedded content may request."""
    for p in each_page(site, rec):
        value = p.headers.get("permissions-policy")
        if value:
            rec(p.label, PASS, value[:100])
        else:
            rec(p.label, FINDING, "absent", LOW, PLATFORM,
                "Embedded content is not barred from asking for powerful browser features.")


# --------------------------------------------------------------------------- cookies

SESSION_LIKE = re.compile(r"sess|auth|login|token|crumb|sid", re.I)


def test_cookie_flags(site, rec):
    """First-party cookies carry Secure, HttpOnly and SameSite (names and flags only; values are never read or kept)."""
    any_cookie = False
    for p in each_page(site, rec):
        for name, flags in p.header_cookies:
            any_cookie = True
            secure, http_only = "secure" in flags, "httponly" in flags
            same_site = flags.get("samesite") or "unset"
            detail = f"{name}: Secure={'yes' if secure else 'no'}, HttpOnly={'yes' if http_only else 'no'}, SameSite={same_site}"
            if not secure:
                rec(p.label, FINDING, detail, MEDIUM, PLATFORM, f"Cookie {name} can be sent over plain http.")
            elif not http_only and SESSION_LIKE.search(name):
                rec(p.label, FINDING, detail, LOW, PLATFORM,
                    f"Cookie {name} looks session- or CSRF-related and is readable by page scripts "
                    "(Squarespace's crumb is read by script by design).")
            elif same_site == "unset":
                rec(p.label, FINDING, detail, LOW, PLATFORM,
                    f"Cookie {name} has no SameSite; browsers default to Lax, so this is minor.")
            else:
                rec(p.label, PASS, detail)
        for name, secure, same_site in p.script_cookies:
            any_cookie = True
            detail = f"{name}: set by JavaScript (HttpOnly impossible), Secure={'yes' if secure else 'no'}, SameSite={same_site}"
            if secure:
                rec(p.label, PASS, detail)
            else:
                rec(p.label, FINDING, detail, LOW, PLATFORM,
                    f"Script-set cookie {name} lacks Secure; typically analytics, so low impact.")
    if not any_cookie and any(not p.error for p in site.pages):
        rec("all pages", NA, "no first-party cookies were set")


# --------------------------------------------------------------------------- mixed content

def test_mixed_content(site, rec):
    """No http:// scripts, styles, images or iframes on https pages; browsers block or downgrade-warn on them."""
    for p in each_page(site, rec):
        active, passive = set(), set()
        for url, kind in p.requests:
            if url.startswith("http://"):
                (active if kind in ("script", "stylesheet", "document", "xhr", "fetch") else passive).add(url)
        dom = p.dom or {}
        for key in ("scripts", "styles", "iframes"):
            active |= {i["src"] for i in dom.get(key, []) if (i.get("src") or "").startswith("http://")}
        for i in dom.get("images", []) + dom.get("media", []):
            passive |= {u for u in (i.get("src"), i.get("dataSrc")) if u and u.startswith("http://")}
        if active:
            rec(p.label, FINDING, f"{len(active)} active: " + ", ".join(sorted(active)[:3]), HIGH, OWNER_CONTENT,
                "An http script, style or frame on an https page can be altered in transit; browsers block it.")
        if passive:
            rec(p.label, FINDING, f"{len(passive)} passive: " + ", ".join(sorted(passive)[:3]), MEDIUM, OWNER_CONTENT,
                "An http image or media file on an https page loses the padlock and can be swapped in transit.")
        if not (active or passive):
            rec(p.label, PASS, f"{len(p.requests)} resources loaded, none over http")


# --------------------------------------------------------------------------- forms

def forms_on(p):
    return (p.dom or {}).get("forms", [])


def test_form_action_is_https(site, rec):
    """Every form submits to an https address (read from the DOM; nothing is submitted)."""
    for p in each_page(site, rec):
        if not forms_on(p):
            rec(p.label, NA, "no forms on the page")
        for i, f in enumerate(forms_on(p), 1):
            where = f["action"] or "(no action attribute: submitted by JavaScript)"
            if f["resolved"].startswith("https://"):
                rec(p.label, PASS, f"form {i}: {where}, resolves to {f['resolved']}")
            else:
                rec(p.label, FINDING, f"form {i}: {where}, resolves to {f['resolved']}", HIGH, OWNER_CONTENT,
                    "Form data would travel unencrypted.")


ANTI_SPAM_NAME = re.compile(r"csrf|xsrf|token|nonce|crumb|honeypot|captcha", re.I)


def test_form_anti_spam_or_csrf(site, rec):
    """Forms carry some anti-spam or anti-forgery measure (token field, honeypot, captcha, or Squarespace's crumb cookie)."""
    crumb = any(name == "crumb" for p in site.pages for name, _ in p.header_cookies)
    for p in each_page(site, rec):
        if not forms_on(p):
            rec(p.label, NA, "no forms on the page")
        for i, f in enumerate(forms_on(p), 1):
            measures = [f"field {x['name'] or x['type']}" for x in f["inputs"] if ANTI_SPAM_NAME.search(x["name"])]
            measures += ["honeypot input (hidden new-password field)" for x in f["inputs"]
                         if x["autocomplete"] == "new-password" and x["tabindex"] == "-1"]
            if f["captcha"] or (p.dom or {}).get("pageCaptcha"):
                measures.append("captcha")
            if crumb:
                measures.append("crumb CSRF cookie")
            if measures:
                rec(p.label, PASS, f"form {i}: " + ", ".join(dict.fromkeys(measures)))
            else:
                rec(p.label, FINDING, f"form {i}: no token, honeypot or captcha seen", MEDIUM, OWNER_SETTINGS,
                    "The form shows no visible defence against automated spam submissions.")


SENSITIVE_INPUT = re.compile(r"pass|card|cc-|cvv|ssn|email|phone|tel", re.I)


def test_sensitive_input_autocomplete(site, rec):
    """Sensitive-looking inputs (password, email, phone, card) carry a deliberate autocomplete value."""
    for p in each_page(site, rec):
        if not forms_on(p):
            rec(p.label, NA, "no forms on the page")
        for i, f in enumerate(forms_on(p), 1):
            sensitive = [x for x in f["inputs"]
                         if x["type"] in ("password", "email", "tel") or SENSITIVE_INPUT.search(x["name"])
                         or SENSITIVE_INPUT.search(x["autocomplete"] or "")]
            if not sensitive:
                rec(p.label, NA, f"form {i}: no sensitive-looking inputs")
                continue
            summary = ", ".join(
                f"{x['name'] or x['type']}={x['autocomplete'] or 'unset'}"
                + (" (not a standard token)" if x["autocomplete"] in ("false", "true") else "")
                for x in sensitive)
            bad = [x for x in sensitive if x["type"] == "password" and x["autocomplete"] is None]
            if bad:
                rec(p.label, FINDING, f"form {i}: {summary}", LOW, PLATFORM,
                    "A password input has no autocomplete hint, so browsers may store it unexpectedly.")
            else:
                rec(p.label, PASS, f"form {i}: {summary}")


# --------------------------------------------------------------------------- information exposure

VERSION = re.compile(r"\d+\.\d+")


def test_server_headers_reveal_no_versions(site, rec):
    """Server and X-Powered-By headers do not reveal software versions an attacker could look up."""
    for p in each_page(site, rec):
        server, powered = p.headers.get("server", ""), p.headers.get("x-powered-by", "")
        detail = f"Server: {server or 'absent'}; X-Powered-By: {powered or 'absent'}"
        if VERSION.search(server) or VERSION.search(powered):
            rec(p.label, FINDING, detail, LOW, PLATFORM, "A version number in a header points attackers at known bugs.")
        elif powered:
            rec(p.label, FINDING, detail, LOW, PLATFORM, "X-Powered-By names the stack, with no benefit to visitors.")
        else:
            rec(p.label, PASS, detail)


COMMENT = re.compile(r"<!--([\s\S]*?)-->")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
KEY_LIKE = re.compile(r"(api[_-]?key|secret|password|passwd|access[_-]?token)\s*[:=]|"
                      r"\b(sk|pk|rk)_(live|test)_[A-Za-z0-9]{8,}|\bAKIA[0-9A-Z]{16}\b", re.I)
INTERNAL_URL = re.compile(r"localhost|127\.0\.0\.1|\b10\.\d+\.\d+\.\d+|192\.168\.|"
                          r"172\.(1[6-9]|2\d|3[01])\.|\.local\b|\.internal\b|//(staging|dev)\.", re.I)


def test_html_comments_leak_nothing(site, rec):
    """HTML comments contain no email addresses, key-like strings or internal URLs (only kinds and counts are reported, never the values)."""
    for p in each_page(site, rec):
        comments = COMMENT.findall(p.html)
        hits = {
            "email address": sum(len(EMAIL.findall(c)) for c in comments),
            "key-like string": sum(len(KEY_LIKE.findall(c)) for c in comments),
            "internal URL": sum(len(INTERNAL_URL.findall(c)) for c in comments),
        }
        found = {k: v for k, v in hits.items() if v}
        if not found:
            rec(p.label, PASS, f"{len(comments)} comments, none sensitive")
            continue
        detail = f"{len(comments)} comments: " + ", ".join(f"{v} {k}" for k, v in found.items())
        severity = HIGH if "key-like string" in found else LOW
        rec(p.label, FINDING, detail, severity, OWNER_CONTENT,
            "Comments in the page source are public; anything sensitive there should be removed.")


def test_console_errors_on_load(site, rec):
    """The page loads without JavaScript console errors, which can signal broken features or failed resources."""
    for p in each_page(site, rec):
        if not p.console_errors:
            rec(p.label, PASS, "no console errors")
        else:
            first = p.console_errors[0].splitlines()[0][:120]
            rec(p.label, FINDING, f"{len(p.console_errors)} errors, first: {first}", LOW, PLATFORM + " or " + EMBED,
                "Errors on load usually mean a script or resource failed; worth a look in the browser console.")


# --------------------------------------------------------------------------- third-party scripts

def external_scripts(p):
    from_dom = {s["src"]: s.get("integrity") for s in (p.dom or {}).get("scripts", []) if not is_first_party(s["src"])}
    for url, kind in p.requests:
        if kind == "script" and not is_first_party(url) and url.startswith("http"):
            from_dom.setdefault(url, None)
    return from_dom


def test_third_party_script_domains(site, rec):
    """Lists every external domain a page loads scripts from; each one can run code with the page's full access."""
    for p in each_page(site, rec):
        domains = sorted({host_of(u) for u in external_scripts(p)})
        rec(p.label, PASS if domains else NA, f"{len(domains)} domains: " + ", ".join(domains) if domains else "none")


def test_third_party_scripts_have_sri(site, rec):
    """External <script> tags carry Subresource Integrity, so a tampered copy on the CDN would be refused."""
    for p in each_page(site, rec):
        scripts = external_scripts(p)
        if not scripts:
            rec(p.label, NA, "no external scripts")
            continue
        missing = sorted({host_of(u) for u, sri in scripts.items() if not sri})
        with_sri = sum(1 for sri in scripts.values() if sri)
        if not missing:
            rec(p.label, PASS, f"all {len(scripts)} external scripts carry integrity")
            continue
        platform_only = all("squarespace" in d for d in missing)
        rec(p.label, FINDING, f"{len(scripts) - with_sri} of {len(scripts)} without SRI, from: " + ", ".join(missing),
            LOW, PLATFORM if platform_only else f"{PLATFORM} for Squarespace scripts; {OWNER_CONTENT} for scripts it added",
            "Without SRI a compromised script host could serve altered code; SRI is impractical for "
            "auto-updating platform bundles, so this mostly applies to scripts the owner adds.")


# --------------------------------------------------------------------------- robots and sitemap

def test_robots_txt_contents(site, rec):
    """Records what robots.txt lists (paths are not followed up); it is public and can reveal paths the owner would rather not advertise."""
    r = site.robots
    if "error" in r:
        return rec("/robots.txt", ERROR, f"request failed: {r['error']}")
    if r["status"] != 200:
        return rec("/robots.txt", NA, f"HTTP {r['status']}")
    lines = [line.split("#", 1)[0].strip() for line in r["text"].splitlines()]
    disallow = [line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("disallow:")]
    sitemaps = [line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("sitemap:")]
    agents = {line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("user-agent:")}
    unique = list(dict.fromkeys(d for d in disallow if d))
    rec("/robots.txt", PASS,
        f"{len(agents)} user-agent groups, {len(disallow)} Disallow rules ({len(unique)} unique paths: "
        + ", ".join(unique[:12]) + ("..." if len(unique) > 12 else "") + f"); Sitemap: {', '.join(sitemaps) or 'none'}")


def test_sitemap_contents(site, rec):
    """Records what sitemap.xml lists (no listed URL is fetched) and whether the pages under test are in it."""
    r = site.sitemap
    if "error" in r:
        return rec("/sitemap.xml", ERROR, f"request failed: {r['error']}")
    if r["status"] != 200:
        return rec("/sitemap.xml", NA, f"HTTP {r['status']}")
    locs = re.findall(r"<loc>\s*([^<]+?)\s*</loc>", r["text"])
    if "<sitemapindex" in r["text"]:
        return rec("/sitemap.xml", PASS, f"sitemap index of {len(locs)} child sitemaps (not followed)")
    listed = {u.rstrip("/") for u in locs}
    missing = [label for label, url in PAGES if url.rstrip("/") not in listed]
    rec("/sitemap.xml", PASS, f"{len(locs)} URLs listed; pages under test "
        + (f"not listed: {', '.join(missing)}" if missing else "all listed"))
