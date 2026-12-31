"""Shared helpers for the research-integrity tracker.

Everything here talks to public scholarly APIs (Crossref, OpenAlex, the
Wayback Machine) politely: one identified client, retries with backoff,
and respect for 429 rate limits.
"""
import hashlib
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

MAILTO = os.environ.get("TRACKER_MAILTO", "research@asturiasproject.com")
UA = f"AsturiasIntegrityTracker/1.0 (mailto:{MAILTO})"
SITE_DATA = os.environ.get("TRACKER_SITE_DATA", "data/integrity")

# Scope: OpenAlex fields 33 (Social Sciences) and 32 (Psychology),
# journal articles with a DOI, published 2005-2025.
SCOPE_FILTER = ("primary_topic.field.id:33|32,type:article,has_doi:true,"
                "publication_year:2005-2025")
FIELDS = {33: "Social sciences", 32: "Psychology"}
# Papers whose full text we fingerprint: open access and cited 50+ times.
TEXT_TIER_MIN_CITES = 50


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


DEADLINE = None  # set by Budget: no request or retry wait runs past the current step's time


def _left():
    return None if DEADLINE is None else DEADLINE - time.time()


MAX_NAP = 120      # no single wait is longer than this
CLOSED = {}        # host -> when it will answer again, for a service that says "come back in hours"
MISSED = 0         # requests given up on, so a caller can tell a short answer from an empty one


def _host(url):
    return urllib.parse.urlsplit(url).netloc


def _missed():
    global MISSED
    MISSED += 1


def _nap(sec):
    sec = min(sec, MAX_NAP)
    left = _left()
    time.sleep(max(0, min(sec, left - 3)) if left is not None else sec)


def get(url, params=None, headers=None, timeout=90, tries=6, raw=False, method="GET", body=None):
    """GET a URL and return parsed JSON (or bytes when raw=True).

    Returns None on a 404. Retries on network errors, 429 and 5xx.
    """
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    delay = 3
    for attempt in range(tries):
        left = _left()
        if (left is not None and left < 5) or CLOSED.get(_host(url), 0) > time.time():
            _missed()
            return None  # this step's time is up: stop asking, let the step save and exit
        try:
            if left is not None:
                timeout = max(5, min(timeout, left - 2))
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(url, headers=h, data=data, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out = r.read()
                return out if raw else json.loads(out)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            # OpenAlex answers 403 when a client goes over its rate, so retry it there.
            if e.code in (429, 500, 502, 503, 504) or (e.code == 403 and "api.openalex.org" in url):
                wait = e.headers.get("Retry-After")
                if wait and wait.isdigit() and int(wait) > 300:   # the day's allowance is used up: do without it, don't wait for it
                    CLOSED[_host(url)] = time.time() + int(wait)
                    log(f"{_host(url)} is closed to us for {int(wait) // 60} minutes; going on without it")
                    _missed()
                    return None
                _nap(float(wait) if wait and wait.isdigit() else delay)
                delay = min(delay * 2, 120)
                continue
            if e.code in (400, 401, 403, 410, 451):
                return None
            _nap(delay)
        except Exception:
            _nap(delay)
            delay = min(delay * 2, 120)
    _missed()
    return None


def openalex_headers():
    # The OpenAlex key, if set as a repo secret, is sent only as a header
    # and never written to disk or logs.
    key = os.environ.get("OPENALEX_API_KEY")
    return {"Authorization": f"Bearer {key}"} if key else None


def tidy(w):
    """One Crossref record with every field in the shape the rest of the code expects. Anything malformed is dropped, so a
    single bad record can never stop a day's run. Returns None when there is no usable DOI."""
    if not isinstance(w, dict) or not isinstance(w.get("DOI"), str) or not re.match(r"10\.\d{4,9}/\S", w["DOI"].strip()):
        return None
    w = dict(w)
    for k in ("title", "container-title"):
        if k in w:
            v = w[k] if isinstance(w[k], list) else [w[k]]
            w[k] = [x for x in v if isinstance(x, str)]
    for k in ("publisher", "type", "volume", "issue", "page"):
        if k in w and not isinstance(w[k], str):
            w[k] = ""

    def date(d):
        if not isinstance(d, dict):
            return {}
        out = {}
        p = d.get("date-parts")
        if isinstance(p, list) and p and isinstance(p[0], list) and p[0] and all(isinstance(x, int) and not isinstance(x, bool) for x in p[0]):
            y, m, dd = (p[0] + [1, 1])[:3]
            if 1500 < y < 2200 and 1 <= m <= 12 and 1 <= dd <= 31:
                out["date-parts"] = [p[0][:3]]
        if isinstance(d.get("date-time"), str) and re.match(r"\d{4}-\d\d-\d\d", d["date-time"]):
            out["date-time"] = d["date-time"]
        return out
    for k in ("created", "deposited", "issued", "indexed", "published"):
        if k in w:
            w[k] = date(w[k])
    for k in ("update-to", "updated-by"):
        if k in w:
            keep = []
            for u in w[k] if isinstance(w[k], list) else []:
                if isinstance(u, dict) and isinstance(u.get("DOI"), str) and re.match(r"(https?://\S+/)?10\.\d{4,9}/\S", u["DOI"].strip()) and isinstance(u.get("type"), str):
                    keep.append(dict(u, updated=date(u.get("updated")), source=u["source"] if isinstance(u.get("source"), str) else "publisher"))
            w[k] = keep
    if "assertion" in w:
        w["assertion"] = [a for a in w["assertion"] if isinstance(a, dict)] if isinstance(w["assertion"], list) else []
    return w


def crossref(path="works", **params):
    params.setdefault("mailto", MAILTO)
    d = get(f"https://api.crossref.org/{path}", params)
    m = d.get("message") if isinstance(d, dict) else None
    if isinstance(m, dict) and isinstance(m.get("items"), list):
        m["items"] = [x for x in map(tidy, m["items"]) if x]
    elif isinstance(m, dict) and "DOI" in m and path.startswith("works/"):
        d["message"] = tidy(m) or m
    return d


def openalex(path="works", **params):
    params.setdefault("mailto", MAILTO)
    return get(f"https://api.openalex.org/{path}", params, headers=openalex_headers())


def norm_doi(d):
    if not d:
        return None
    d = d.strip().lower()
    d = re.sub(r"^https?://(dx\.)?doi\.org/", "", d)
    d = d.replace("%3c", "<").replace("%3e", ">")                 # some lists escape the brackets in old Wiley DOIs
    d = re.sub(r"^(10\.(\d{4,9})/\S{6,}?)10\.\2/\S+$", r"\1", d)     # and a few hold the same DOI pasted twice
    return d or None


def h64(s):
    """Stable 64-bit signed hash of a string (fits SQLite INTEGER)."""
    b = hashlib.blake2b((s or "").encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(b, "big", signed=True)


STATE_DIR = os.environ.get("TRACKER_STATE", "state")


def db():
    """Open the tracker database: four SQLite files attached together, so each
    stays well under GitHub's 2 GB limit for a release file."""
    os.makedirs(STATE_DIR, exist_ok=True)
    c = sqlite3.connect(os.path.join(STATE_DIR, "core.sqlite"), timeout=60)
    for alias, name in (("sc", "scope"), ("mf", "meta"), ("tx", "text")):
        c.execute(f"ATTACH DATABASE ? AS {alias}", (os.path.join(STATE_DIR, f"{name}.sqlite"),))
    c.executescript(SCHEMA)
    return c


def kv_get(c, k, default=None):
    r = c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else default


def kv_set(c, k, v):
    c.execute("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)", (k, json.dumps(v)))
    c.commit()


SCHEMA = """
CREATE TABLE IF NOT EXISTS main.kv(k TEXT PRIMARY KEY, v TEXT);
-- Every paper in scope (about 10.8 million rows, kept lean).
CREATE TABLE IF NOT EXISTS sc.scope(
  doi TEXT PRIMARY KEY, field INTEGER, year INTEGER, cites INTEGER,
  src INTEGER, oa_pdf TEXT) WITHOUT ROWID;
-- Journal names, and titles fetched only for papers the site or a review shows.
CREATE TABLE IF NOT EXISTS main.src(src INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS main.titles(doi TEXT PRIMARY KEY, title TEXT) WITHOUT ROWID;
-- Announced notices (corrections, errata, retractions) for papers in scope.
CREATE TABLE IF NOT EXISTS main.notices(
  notice_doi TEXT, target_doi TEXT, kind TEXT, date TEXT, journal TEXT,
  PRIMARY KEY(notice_doi, target_doi));
CREATE INDEX IF NOT EXISTS main.notices_target ON notices(target_doi);
-- Retraction Watch rows (retractions, expressions of concern, reasons).
CREATE TABLE IF NOT EXISTS main.rw(target_doi TEXT, nature TEXT, date TEXT, reasons TEXT, subject TEXT, journal TEXT);
CREATE INDEX IF NOT EXISTS main.rw_doi ON rw(target_doi);
-- Every retracted paper from all three sources, one row each (built by master.py).
CREATE TABLE IF NOT EXISTS main.retracted(key TEXT PRIMARY KEY, doi TEXT, date TEXT, sources TEXT, title TEXT, journal TEXT,
  publisher TEXT, replaced INTEGER DEFAULT 0) WITHOUT ROWID;
-- Papers named in notices that turned out to be outside scope.
CREATE TABLE IF NOT EXISTS main.outscope(doi TEXT PRIMARY KEY) WITHOUT ROWID;
-- Field and domain of papers named in recent notices, in every field (for the all-fields board and counts).
CREATE TABLE IF NOT EXISTS main.nfield(doi TEXT PRIMARY KEY, field TEXT, domain TEXT, year INTEGER,
  cites INTEGER, title TEXT, journal TEXT) WITHOUT ROWID;
-- Last seen Crossref metadata fingerprint for each paper.
CREATE TABLE IF NOT EXISTS mf.meta_fp(
  doi TEXT PRIMARY KEY, deposited TEXT, seen TEXT,
  f_title INTEGER, f_abstract INTEGER, f_authors INTEGER, f_refs INTEGER,
  n_refs INTEGER, n_authors INTEGER, authors TEXT, updated_by TEXT) WITHOUT ROWID;
-- Last seen full-text fingerprint for open-access papers in the text tier.
CREATE TABLE IF NOT EXISTS tx.text_fp(
  doi TEXT PRIMARY KEY, checked TEXT, url TEXT, n_chars INTEGER, n_pages INTEGER,
  f_numbers INTEGER, n_numbers INTEGER, minhash BLOB, fails INTEGER DEFAULT 0,
  archived TEXT, wayback_checked TEXT) WITHOUT ROWID;
-- Candidate unannounced changes, waiting for human review.
CREATE TABLE IF NOT EXISTS main.changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, doi TEXT, kind TEXT, detected TEXT,
  severity INTEGER, summary TEXT, detail TEXT, evidence TEXT,
  status TEXT DEFAULT 'new', issue INTEGER);
CREATE INDEX IF NOT EXISTS main.changes_doi ON changes(doi);
-- Who funded each corrected or retracted paper (Crossref funder records).
CREATE TABLE IF NOT EXISTS main.funding(doi TEXT PRIMARY KEY, checked TEXT, funders TEXT, federal TEXT) WITHOUT ROWID;
-- Prominence of corrected, retracted or flagged papers: citations and the authors' h-index.
CREATE TABLE IF NOT EXISTS main.prominence(doi TEXT PRIMARY KEY, checked TEXT, cites INTEGER,
  authors TEXT, top_author TEXT, top_h INTEGER, prominent INTEGER) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS main.author_h(id TEXT PRIMARY KEY, name TEXT, h INTEGER, cites INTEGER) WITHOUT ROWID;
-- Archived versions of each open-access PDF, from the Wayback Machine's index.
CREATE TABLE IF NOT EXISTS tx.cdx(doi TEXT PRIMARY KEY, url TEXT, checked TEXT, n_digests INTEGER,
  first_ts TEXT, last_ts TEXT, versions TEXT, compared TEXT) WITHOUT ROWID;
"""


def src_id(c, source):
    """Store a journal's name once and return its numeric OpenAlex id."""
    if not source or not source.get("id"):
        return None
    sid = int(str(source["id"]).rsplit("/S", 1)[-1])
    c.execute("INSERT OR IGNORE INTO src(src,name) VALUES(?,?)", (sid, (source.get("display_name") or "")[:200]))
    return sid


def ensure_titles(c, dois):
    """Fetch titles from OpenAlex for papers we're about to show, 50 at a time."""
    need = [d for d in dict.fromkeys(dois) if d and not c.execute("SELECT 1 FROM titles WHERE doi=?", (d,)).fetchone()]
    for i in range(0, len(need), 50):
        chunk = need[i:i + 50]
        r = openalex("works", filter="doi:" + "|".join(chunk), select="doi,title", **{"per-page": "50"})
        for w in (r or {}).get("results", []):
            c.execute("INSERT OR REPLACE INTO titles VALUES(?,?)", (norm_doi(w.get("doi")), (w.get("title") or "")[:400]))
    c.commit()


def in_scope(c, doi):
    return c.execute("SELECT 1 FROM scope WHERE doi=?", (doi,)).fetchone() is not None


def notice_since(c, doi, since_iso, slack_days=45):
    """True if a correction, retraction or concern for this paper is dated on or after
    since_iso (less some slack, since notices are often dated before they are filed)."""
    import datetime
    since = (since_iso or "1900-01-01")[:10]
    since = (datetime.date.fromisoformat(since) - datetime.timedelta(days=slack_days)).isoformat()
    q = "SELECT 1 FROM {} WHERE target_doi=? AND (date IS NULL OR date>=?) LIMIT 1"
    return bool(c.execute(q.format("notices"), (doi, since)).fetchone()
                or c.execute(q.format("rw"), (doi, since)).fetchone())


def whole_site_gone(c, table, doi, bad, good=("ok",)):
    """True if this paper's publisher is answering "not found" for a large share of its papers at once. That is a broken
    or rebuilt website, not a set of quiet removals, so nothing is claimed about any one paper while it lasts."""
    reg = doi.split("/")[0]
    rows = dict(c.execute(f"SELECT state, COUNT(*) FROM {table} WHERE doi>=? AND doi<? AND checked>=date('now','-45 days') GROUP BY state",
                          (reg + "/", reg + "0")).fetchall())
    n_bad, n_good = sum(rows.get(s, 0) for s in bad), sum(rows.get(s, 0) for s in good)
    if n_bad >= 5 and n_bad > 0.2 * (n_bad + n_good):
        log(f"held: {reg} answers 'not found' for {n_bad} of {n_bad + n_good} papers, so {doi} is not reported")
        return True
    return False


# Retraction reasons, grouped. Order matters: a retraction goes in the first group
# whose reasons it lists. "Fabrication or misconduct" holds only notices that say so
# outright; vaguer "concerns about data" go in their own group, so the site never
# reports a concern as a proven fabrication.
RW_GROUPS = [
    # Order matters: a notice usually lists several reasons, and the first group that matches wins.
    # Groups that cast doubt on the findings come first, so a paper retracted for unreliable data
    # *and* citation problems is filed under the data problem.
    ("paper mills and compromised peer review", ["Paper Mill", "Compromised Peer Review", "Rogue Editor",
                                                 "Computer-Aided Content or Computer-Generated Content",
                                                 "Concerns/Issues about Third Party Involvement",
                                                 "Concerns/Issues about Peer Review"]),
    # Only notices that name fabrication, falsification, manipulation or a misconduct finding.
    ("fabrication or misconduct", ["Falsification/Fabrication of Data", "Falsification/Fabrication of Results",
                                   "Manipulation of Images", "Manipulation of Results", "Duplication of/in Image",
                                   "Misconduct by Author", "Misconduct - Official Investigation(s) and/or Finding(s)"]),
    ("unreliable or unverifiable data", ["Concerns/Issues about Data", "Unreliable Data",
                                         "Unreliable Results and/or Conclusions", "Results Not Reproducible",
                                         "Concerns/Issues about Results and/or Conclusions",
                                         "Original Data and/or Images not Provided and/or not Available",
                                         "Concerns/Issues about Image"]),
    ("honest error", ["Error in Data", "Error in Analyses", "Error in Results and/or Conclusions",
                      "Error in Methods", "Error in Image"]),
    ("plagiarism and duplication", ["Plagiarism of/in Article", "Plagiarism of Text", "Plagiarism of Data",
                                    "Plagiarism of Image", "Euphemisms for Plagiarism",
                                    "Duplication of/in Article", "Euphemisms for Duplication", "Duplication of Text",
                                    "Duplication of Data", "Concerns/Issues about Referencing/Attributions"]),
    ("consent and ethics approval", ["Lack of IRB/IACUC Approval and/or Compliance",
                                     "Informed/Patient Consent - None/Withdrawn",
                                     "Concerns/Issues about Human Subject Welfare", "Ethical Violations by Author"]),
]
# Retractions driven by objections or complaints, with no named fabrication, error, plagiarism
# or paper mill, form their own group: the notice doesn't establish a problem with the findings.
OBJECTION_REASONS = ("Objections by Third Party", "Complaints about Author")


def reason_group(reasons):
    rs = {r.strip().lstrip("+") for r in (reasons or "").split(";") if r.strip()}
    group = None
    for g, keys in RW_GROUPS:
        if rs & set(keys):
            group = g
            break
    if rs & set(OBJECTION_REASONS) and group in (None, "unreliable or unverifiable data"):
        return "objections or complaints"
    return group


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def today():
    return time.strftime("%Y-%m-%d", time.gmtime())


class Budget:
    """Stop a step after a set number of minutes so the daily run fits in its job."""

    def __init__(self, minutes):
        global DEADLINE
        self.end = time.time() + 60 * float(minutes)
        DEADLINE = self.end  # the budget in use sets how long any one request may wait

    def left(self, margin=0):
        """Is there time left? Loops that start slow requests pass a margin in seconds, so the last batch can finish
        properly. Without it, every request made in the final seconds gives up at once and looks like a failure."""
        global DEADLINE
        DEADLINE = self.end  # a step that switches between budgets keeps the right one active
        return time.time() < self.end - margin
