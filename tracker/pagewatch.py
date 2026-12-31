"""Watch each paper's DOI record, web page, PDF link and linked data for quiet removals and edits.

Catches what publishers don't announce:
  * DOI records that disappear, or start pointing somewhere else (a homepage, a "not found" page).
  * Paper pages that go missing, lose their PDF, or quietly gain a "retracted", "withdrawn",
    "temporarily removed" or "expression of concern" banner with no notice on record.
  * Titles and author lists changed on the paper's page.
  * Linked datasets and supplements (OSF, Zenodo, Figshare) that are deleted, made private,
    or replaced with a new version after publication.

Every paper is archived in the Wayback Machine the first time it is seen (unless a recent copy
already exists), and again whenever a change is detected, so each finding can be shown against
a public, timestamped copy.

Robustness rules:
  * A block (403, 429, 503, a robot check) is never counted as a removal.
  * Removals must be seen on two checks at least two days apart before they are logged.
  * When many DOI records from the same site move to the same new site in one run, that is a
    platform migration, not a removal, and is not logged.
  * Nothing is logged if a correction, retraction or concern notice is already on record.
Usage: python pagewatch.py MINUTES
"""
import concurrent.futures as cf
import datetime
import hashlib
import html as htmlmod
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import common
from common import Budget, db, log, notice_since, now_iso

BROWSER_UA = "Mozilla/5.0 (compatible; AsturiasIntegrityTracker/1.0; +https://asturiasproject.com/integrity.html)"
HOT_DAYS, COLD_DAYS = 7, 30          # how often important papers / everything else are rechecked
CONFIRM_GAP_DAYS = 2                  # a removal must be seen again at least this many days later
MIGRATION_BATCH = 20                  # this many DOIs moving between the same two sites = migration
MAX_SAVES = int(os.environ.get("TRACKER_WAYBACK_SAVES", "40"))
MAX_BYTES = 1_500_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS main.pw_handle(doi TEXT PRIMARY KEY, checked TEXT, url TEXT, ts TEXT, state TEXT,
  strikes INTEGER DEFAULT 0, first_bad TEXT, prev_url TEXT, logged TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS main.pw_page(doi TEXT PRIMARY KEY, checked TEXT, first_seen TEXT, status INTEGER,
  state TEXT, final_url TEXT, title TEXT, title_h TEXT, authors_h TEXT, n_authors INTEGER, pdf_url TEXT,
  pdf_state TEXT, banners TEXT, data_links TEXT, strikes INTEGER DEFAULT 0, pdf_strikes INTEGER DEFAULT 0,
  first_bad TEXT, archived TEXT, logged TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS main.pw_data(link TEXT PRIMARY KEY, doi TEXT, kind TEXT, checked TEXT,
  first_seen TEXT, state TEXT, fp TEXT, version TEXT, strikes INTEGER DEFAULT 0, first_bad TEXT,
  logged TEXT) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS main.pw_data_doi ON pw_data(doi);
"""

# ---------------------------------------------------------------- HTTP

def http(url, method="GET", accept="text/html,application/xhtml+xml,*/*;q=0.8", timeout=30, max_bytes=MAX_BYTES):
    """Return (state, status, final_url, body). state is ok / missing / blocked / error / late.

    Never raises. "late" means the step ran out of time before asking: nothing was learned, so callers must not
    record it, or the paper would wait a month for its next check."""
    left = common._left()
    if left is not None and left < 8:
        return "late", None, url, b""
    if left is not None:
        timeout = max(5, min(timeout, left - 4))
    req = urllib.request.Request(url, method=method, headers={"User-Agent": BROWSER_UA, "Accept": accept,
                                                               "Accept-Language": "en"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(max_bytes) if method == "GET" else b""
            st = "blocked" if looks_blocked(body) else "error" if looks_down(body) or (method == "GET" and not body.strip()) else "ok"
            return st, r.status, r.geturl(), body
    except urllib.error.HTTPError as e:
        body = b""
        try:
            body = e.read(200_000)
        except Exception:
            pass
        if e.code in (404, 410):
            return "missing", e.code, getattr(e, "url", url) or url, body
        if e.code in (401, 403, 405, 406, 429, 451, 999) or looks_blocked(body):   # a plain 503 is an outage, not a refusal
            return "blocked", e.code, url, body
        return "error", e.code, url, body
    except Exception:
        left = common._left()
        return ("late" if left is not None and left < 8 else "error"), None, url, b""


BLOCK_MARKS = (b"client challenge", b"cf-chl", b"challenge-platform", b"just a moment", b"captcha", b"are you a robot",
               b"access denied", b"request unsuccessful", b"incapsula", b"perimeterx", b"enable javascript and cookies")


def looks_blocked(body):
    head = (body or b"")[:60000].lower()
    return any(m in head for m in BLOCK_MARKS) and len(head) < 60000 and b"citation_title" not in head


OUTAGE = re.compile(rb"scheduled maintenance|(site|service|system|server|we are|currently|temporarily)[^<]{0,40}(maintenance|unavailable|offline)|"
                    rb"be back (soon|shortly)|experiencing (technical|some) (difficulties|issues)|service interruption|bad gateway|gateway time-?out", re.I)


def looks_down(body):
    """A short page about an outage, served as if all were well. A real paper's page names the paper in its meta tags."""
    head = (body or b"")[:60000]
    return b"citation_title" not in head and len(head) < 20000 and bool(OUTAGE.search(head))


def site_page(c, title_h):
    """Is this "title" shared by several papers? Then it was a page about the site, never the paper's own title."""
    known = common.kv_get(c, "pw_site_titles") or []
    if title_h in known:
        return True
    if c.execute("SELECT COUNT(*) FROM (SELECT 1 FROM pw_page WHERE title_h=? LIMIT 4)", (title_h,)).fetchone()[0] < 4:
        return False
    common.kv_set(c, "pw_site_titles", (known + [title_h])[-500:])
    return True


# ---------------------------------------------------------------- parsing

META = re.compile(r"<meta\b[^>]*>", re.I)
ATTR = re.compile(r'([a-zA-Z_:.-]+)\s*=\s*("([^"]*)"|\'([^\']*)\')')
TITLE_TAG = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
TAGS = re.compile(r"<script\b.*?</script>|<style\b.*?</style>|<[^>]+>", re.I | re.S)
WS = re.compile(r"\s+")

# Banners must talk about *this* paper, so site-wide links ("Retraction policy") don't match.
BANNERS = {
    "retracted": re.compile(r"\b(this (article|paper|chapter|study) (has been|was|is) retracted|retracted article\b|"
                            r"retraction note to:|notice of retraction|^\s*retracted\s*:)", re.I | re.M),
    "withdrawn": re.compile(r"\bthis (article|paper|chapter) (has been|was|is) withdrawn|\barticle withdrawn\b|"
                            r"^\s*withdrawn\s*:", re.I | re.M),
    "removed": re.compile(r"\bthis (article|paper|chapter|content) (has been|was|is) (temporarily )?removed|"
                          r"\b(article|content) temporarily (removed|unavailable)", re.I),
    "concern": re.compile(r"\bexpression of concern\b(?! policy)", re.I),
    "under_investigation": re.compile(r"\b(this|the) (article|paper) is (currently )?under investigation|"
                                      r"editor'?s? note:? .{0,80}(concerns|investigation)", re.I),
}
NOT_FOUND = re.compile(r"(the (page|article|content) you (are looking for|requested|tried to access) "
                       r"(could not be found|does not exist|is (no longer|not) available)|doi not found|"
                       r"page not found|article not found|no longer available)", re.I)
DATA_LINKS = [
    ("osf", re.compile(r"(?:https?://)?osf\.io/([a-z0-9]{5})\b(?![a-z0-9])", re.I)),
    ("zenodo", re.compile(r"zenodo\.org/(?:record|records)/(\d{4,})", re.I)),
    ("zenodo", re.compile(r"10\.5281/zenodo\.(\d{4,})", re.I)),
    ("figshare", re.compile(r"figshare\.com/articles/(?:[^/\s\"'<>]+/)*?(\d{6,})", re.I)),
    ("figshare", re.compile(r"10\.6084/m9\.figshare\.(\d{6,})", re.I)),
]
OSF_SKIP = {"about", "login", "terms", "share", "prereg", "preprints", "registries", "support", "search",
            "institutions", "meetings", "myprojects", "dashboard", "register", "forgotpassword"}


def metas(html):
    out = {}
    for m in META.finditer(html):
        a = {k.lower(): (v1 if v1 is not None and v1 != "" else v2) for k, _, v1, v2 in ATTR.findall(m.group(0))}
        name = (a.get("name") or a.get("property") or "").lower()
        if name and a.get("content") is not None:
            out.setdefault(name, []).append(htmlmod.unescape(a["content"]).strip())
    return out


def norm_text(s):
    s = htmlmod.unescape(s or "").lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return WS.sub(" ", s).strip()


def h(s):
    return hashlib.sha1(s.encode()).hexdigest()[:16] if s else None


def parse_page(raw, base_url=""):
    """Pull the stable parts of a paper page: title, authors, PDF link, banners, data links."""
    html = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else (raw or "")
    m = metas(html)
    title = (m.get("citation_title") or m.get("dc.title") or m.get("og:title") or [""])[0]
    if not title:
        t = TITLE_TAG.search(html)
        title = htmlmod.unescape(WS.sub(" ", t.group(1))).strip() if t else ""
    authors = m.get("citation_author") or m.get("dc.creator") or []
    pdf = (m.get("citation_pdf_url") or [None])[0]
    if pdf:
        pdf = urllib.parse.urljoin(base_url, pdf)
    text = WS.sub(" ", TAGS.sub(" ", html[:600000]))
    text = htmlmod.unescape(text)
    found = sorted(k for k, rx in BANNERS.items() if rx.search(text) or rx.search(title))
    links = set()
    for kind, rx in DATA_LINKS:
        for g in rx.findall(html):
            if kind == "osf" and g.lower() in OSF_SKIP:
                continue
            links.add(f"{kind}:{g.lower() if kind == 'osf' else g}")
    is_article = bool(m.get("citation_title") or m.get("citation_doi") or m.get("dc.identifier") or authors)
    not_found = bool(NOT_FOUND.search(text[:20000])) and not is_article
    return {"title": title, "title_h": h(norm_text(title)), "authors_h": h("|".join(sorted(norm_text(a) for a in authors))),
            "n_authors": len(authors), "pdf_url": pdf, "banners": found, "data_links": sorted(links),
            "is_article": is_article, "not_found": not_found}


# ---------------------------------------------------------------- outside services

def handle_record(doi):
    """The DOI's registration record: (state, url, timestamp). state: ok / missing / blocked / error."""
    st, code, _, body = http(f"https://doi.org/api/handles/{urllib.parse.quote(doi, safe='/')}?type=URL",
                             accept="application/json", timeout=20)
    if st == "missing" and body:
        try:
            if json.loads(body).get("responseCode") == 100:
                return "missing", None, None
        except Exception:
            pass
        return "missing", None, None
    if st != "ok":
        return st, None, None
    try:
        d = json.loads(body)
    except Exception:
        return "error", None, None
    if d.get("responseCode") == 100:
        return "missing", None, None
    if d.get("responseCode") != 1:
        return "error", None, None
    for v in d.get("values") or []:
        if v.get("type") == "URL":
            return "ok", (v.get("data") or {}).get("value"), v.get("timestamp")
    return "error", None, None


def wayback_recent(url, days=365):
    """URL of a Wayback copy made in the last `days`, or None."""
    st, _, _, body = http("https://archive.org/wayback/available?url=" + urllib.parse.quote(url, safe=""),
                          accept="application/json", timeout=20)
    if st != "ok":
        return None
    try:
        c = (json.loads(body).get("archived_snapshots") or {}).get("closest") or {}
    except Exception:
        return None
    if not c.get("available") or not c.get("timestamp"):
        return None
    when = datetime.datetime.strptime(c["timestamp"][:8], "%Y%m%d").date()
    return c.get("url") if (datetime.date.today() - when).days <= days else None


_saves = {"n": 0}


def wayback_save(url):
    """Ask the Wayback Machine to keep a copy now. Returns the archive link or None."""
    if _saves["n"] >= MAX_SAVES:
        return None
    _saves["n"] += 1
    keys = os.environ.get("WAYBACK_KEYS")  # optional "access:secret" from archive.org, for a higher limit
    req = urllib.request.Request("https://web.archive.org/save/" + url, headers={
        "User-Agent": BROWSER_UA, **({"Authorization": f"LOW {keys}"} if keys else {})})
    left = common._left()
    if left is not None and left < 60:
        return None
    try:
        with urllib.request.urlopen(req, timeout=min(120, (left or 200) - 30)) as r:
            loc = r.geturl()
            if "/web/" in loc:
                return loc
            return f"https://web.archive.org/web/{now_iso()[:10].replace('-', '')}/{url}"
    except Exception:
        return None
    finally:
        time.sleep(4)  # be gentle: the free save service allows a few saves a minute


def check_data(link):
    """(state, fingerprint, version) for a linked dataset. state: ok / gone / private / blocked / error."""
    kind, ident = link.split(":", 1)
    if kind == "osf":
        st, code, _, body = http(f"https://api.osf.io/v2/guids/{ident}/?resolve=true", accept="application/json")
    elif kind == "zenodo":
        st, code, _, body = http(f"https://zenodo.org/api/records/{ident}", accept="application/json")
    elif kind == "figshare":
        st, code, _, body = http(f"https://api.figshare.com/v2/articles/{ident}", accept="application/json")
    else:
        return "error", None, None
    if st == "missing":
        return "gone", None, None
    if st == "blocked" and code in (401, 403) and kind == "osf":
        return "private", None, None
    if st != "ok":
        return st, None, None
    try:
        d = json.loads(body)
    except Exception:
        return "error", None, None
    if kind == "osf":
        a = ((d.get("data") or {}).get("attributes") or {})
        fp = h(json.dumps([a.get("title"), a.get("date_modified"), a.get("public")], sort_keys=True))
        if a.get("public") is False:
            return "private", fp, a.get("date_modified")
        return "ok", fp, a.get("date_modified")
    if kind == "zenodo":
        files = sorted((f.get("key") or f.get("filename") or "", f.get("checksum") or "") for f in d.get("files") or [])
        status = (d.get("status") or "").lower()
        if status in ("deleted", "removed") or (d.get("metadata") or {}).get("access_right") == "closed":
            return "private", h(json.dumps(files)), str(d.get("revision"))
        return "ok", h(json.dumps(files)), str((d.get("metadata") or {}).get("version") or d.get("revision"))
    files = sorted((f.get("name") or "", f.get("supplied_md5") or f.get("computed_md5") or "") for f in d.get("files") or [])
    return "ok", h(json.dumps(files)), str(d.get("version"))


# ---------------------------------------------------------------- logging

def days_since(iso):
    try:
        return (datetime.datetime.utcnow() - datetime.datetime.fromisoformat(iso[:19])).days
    except Exception:
        return 0


def has_notice(c, doi):
    return notice_since(c, doi, "1900-01-01", 0)


def already(c, doi, key):
    return c.execute("SELECT 1 FROM changes WHERE doi=? AND detail LIKE ? AND detected>=date('now','-180 day')",
                     (doi, f'%"key": "{key}"%')).fetchone() is not None


def log_change(c, doi, kind, severity, summary, detail, evidence, key):
    """Record a candidate for human review, once per paper and finding."""
    if already(c, doi, key):
        return False
    if kind == "page" and c.execute("SELECT 1 FROM changes WHERE doi=? AND kind='vanished'", (doi,)).fetchone() \
            and key.startswith("removed"):
        return False  # vanish.py already logged this paper's page as gone
    detail = dict(detail, key=key)
    c.execute("INSERT INTO changes(doi,kind,detected,severity,summary,detail,evidence) VALUES(?,?,?,?,?,?,?)",
              (doi, kind, now_iso(), severity, summary, json.dumps(detail), json.dumps(evidence)))
    return True


SUSPECT_URL = re.compile(r"(not[-_]?found|404|error|removed|withdrawn|retract|unavailable|/$|^https?://[^/]+/?(index\.html?)?$)", re.I)


def host(u):
    try:
        return urllib.parse.urlsplit(u or "").hostname or ""
    except Exception:
        return ""


# ---------------------------------------------------------------- the checks

def due(c, table, limit, extra_where=""):
    """Papers to check now: anything with a pending strike first, then never-checked important papers,
    then important papers due again, then the rest."""
    hot_cut = (datetime.datetime.utcnow() - datetime.timedelta(days=HOT_DAYS)).isoformat()
    cold_cut = (datetime.datetime.utcnow() - datetime.timedelta(days=COLD_DAYS)).isoformat()
    return [r[0] for r in c.execute(f"""
        SELECT s.doi FROM scope s
        LEFT JOIN {table} t ON t.doi=s.doi
        LEFT JOIN priority q ON q.doi=s.doi
        LEFT JOIN prominence p ON p.doi=s.doi
        WHERE (t.doi IS NULL
               OR t.strikes>0
               OR t.checked < CASE WHEN (q.doi IS NOT NULL OR p.prominent=1 OR s.cites>=100
                                        OR EXISTS(SELECT 1 FROM notices n WHERE n.target_doi=s.doi))
                                   THEN ? ELSE ? END) {extra_where}
        ORDER BY (t.strikes>0) DESC,
                 (q.doi IS NOT NULL OR p.prominent=1 OR s.cites>=100) DESC,
                 (t.doi IS NULL) DESC, COALESCE(q.score,0) DESC, s.cites DESC
        LIMIT ?""", (hot_cut, cold_cut, limit))]


def run_handles(c, b, workers=8, batch=400):
    todo = due(c, "pw_handle", 60000)
    log(f"pagewatch: {len(todo)} DOI records due")
    moves = {}
    pending = []
    with cf.ThreadPoolExecutor(workers) as ex:
        for i in range(0, len(todo), batch):
            if not b.left():
                break
            for doi, (st, url, ts) in zip(todo[i:i + batch], ex.map(handle_record, todo[i:i + batch])):
                row = c.execute("SELECT url, strikes, first_bad, checked FROM pw_handle WHERE doi=?", (doi,)).fetchone()
                old_url, strikes, first_bad, last = row if row else (None, 0, None, None)
                if st in ("blocked", "error", "late"):
                    continue  # say nothing about this record today
                if st == "missing":
                    if strikes == 0 or days_since(last or now_iso()) >= CONFIRM_GAP_DAYS:
                        strikes += 1
                    first_bad = first_bad or now_iso()
                    c.execute("""INSERT INTO pw_handle(doi,checked,url,ts,state,strikes,first_bad,prev_url) VALUES(?,?,?,?,?,?,?,?)
                                 ON CONFLICT(doi) DO UPDATE SET checked=excluded.checked, state='missing',
                                 strikes=excluded.strikes, first_bad=excluded.first_bad""",
                              (doi, now_iso(), old_url, None, "missing", strikes, first_bad, old_url))
                    if strikes >= 2 and old_url and not has_notice(c, doi) and not common.whole_site_gone(c, "pw_handle", doi, ("missing",)):
                        log_change(c, doi, "doi", 3, "DOI record deleted, with no notice on record",
                                   {"was_pointing_to": old_url, "first_seen_missing": first_bad, "checks": strikes},
                                   {"doi_link": f"https://doi.org/{doi}", "archived_copy": wayback_recent(old_url, 3650)},
                                   "removed-doi")
                    continue
                if old_url and url and old_url != url:
                    pending.append((doi, old_url, url))
                    moves[(host(old_url), host(url))] = moves.get((host(old_url), host(url)), 0) + 1
                c.execute("""INSERT INTO pw_handle(doi,checked,url,ts,state,strikes,first_bad,prev_url) VALUES(?,?,?,?,?,0,NULL,?)
                             ON CONFLICT(doi) DO UPDATE SET checked=excluded.checked, url=excluded.url, ts=excluded.ts,
                             state='ok', strikes=0, first_bad=NULL,
                             prev_url=CASE WHEN pw_handle.url!=excluded.url THEN pw_handle.url ELSE pw_handle.prev_url END""",
                          (doi, now_iso(), url, ts, "ok", old_url))
            c.commit()
    # Platform moves roll out over days, so count host-to-host moves over two weeks, and hold a
    # plain move to another site for two weeks before logging it, in case it turns out to be one.
    today = now_iso()[:10]
    hist = common.kv_get(c, "pw_moves") or {}
    for (a_, b_), n in moves.items():
        hist.setdefault(f"{a_}>{b_}", []).append([today, n])
    cutoff = (datetime.date.fromisoformat(today) - datetime.timedelta(days=14)).isoformat()
    hist = {k: [x for x in v if x[0] >= cutoff] for k, v in hist.items()}
    hist = {k: v for k, v in hist.items() if v}
    common.kv_set(c, "pw_moves", hist)
    held = common.kv_get(c, "pw_held_moves") or []
    queue = held + [[doi, old, new, today] for doi, old, new in pending]
    keep = []
    for doi, old, new, seen in queue:
        same_host = host(old) == host(new)
        migration = sum(n for _, n in hist.get(f"{host(old)}>{host(new)}", [])) >= MIGRATION_BATCH
        suspect = bool(SUSPECT_URL.search(new)) and not SUSPECT_URL.search(old)
        if migration or (same_host and not suspect) or has_notice(c, doi):
            continue
        if not suspect and seen > cutoff:
            keep.append([doi, old, new, seen])  # wait and see whether it's part of a migration
            continue
        log_change(c, doi, "doi", 3 if suspect else 2,
                   "DOI now points to a " + ("page that looks like a removal" if suspect else "different site"),
                   {"was": old, "now": new},
                   {"doi_link": f"https://doi.org/{doi}", "archived_before": wayback_recent(old, 3650),
                    "archived_now": wayback_save(new)}, "moved:" + h(new))
    common.kv_set(c, "pw_held_moves", keep[-5000:])
    c.commit()
    log(f"pagewatch: DOI records {dict(c.execute('SELECT state, COUNT(*) FROM pw_handle GROUP BY state').fetchall())}; "
        f"moves this run {sum(moves.values())} (migrations skipped: {sum(v for v in moves.values() if v >= MIGRATION_BATCH)})")


def fetch_page(doi):
    st, code, final, body = http(f"https://doi.org/{doi}")
    p = parse_page(body, final) if st in ("ok", "missing") and body else None
    pdf_state = None
    if st == "ok" and p and p["pdf_url"]:
        ps, pc, _, pb = http(p["pdf_url"], method="GET", accept="application/pdf,*/*;q=0.5", timeout=30, max_bytes=2048)
        if ps == "ok":
            pdf_state = "ok" if pb[:5] == b"%PDF-" or b"pdf" in pb[:200].lower() else "html"
        elif ps == "late":
            st = "late"  # ran out of time halfway through: check the whole paper again next run
        else:
            pdf_state = ps
    return doi, st, code, final, p, pdf_state


def already_gone(c, doi, code, now):
    """The page was missing the first time we looked, so it went before the tracker existed. Confirm it on a second
    check, then look for an archived copy: that proves the paper was once there, and is how old removals are found."""
    r = c.execute("SELECT strikes, first_bad, checked, first_seen FROM pw_page WHERE doi=?", (doi,)).fetchone()
    strikes, first_bad, last, first_seen = r if r else (0, None, None, now)
    if strikes == 0 or days_since(last) >= CONFIRM_GAP_DAYS:
        strikes += 1
    first_bad = first_bad or now
    c.execute("""INSERT OR REPLACE INTO pw_page(doi,checked,first_seen,status,state,strikes,first_bad)
                 VALUES(?,?,?,?,'missing-at-start',?,?)""", (doi, now, first_seen or now, code, strikes, first_bad))
    if strikes < 2 or already(c, doi, "gone-before") or has_notice(c, doi) \
            or common.whole_site_gone(c, "pw_page", doi, ("missing", "missing-at-start")):
        return
    h_ = c.execute("SELECT url FROM pw_handle WHERE doi=?", (doi,)).fetchone()
    copy = (h_ and h_[0] and wayback_recent(h_[0], 36500)) or wayback_recent(f"https://doi.org/{doi}", 36500)
    log_change(c, doi, "page", 3 if copy else 1,
               "Paper's page was already gone when first checked" + (", but an archived copy exists" if copy else ""),
               {"page_status": code, "first_seen_missing": first_bad, "checks": strikes},
               {"doi_link": f"https://doi.org/{doi}", "archived_copy": copy}, "gone-before")


def run_pages(c, b, per_run=6000, workers=6, margin=45):
    # One-time clean-up: until Dec. 24, 2026, papers the run had no time for were recorded as errors and set
    # aside for 30 days. They have no page status and were never read, so put them back in the queue.
    if not common.kv_get(c, "pw_late_fixed"):
        n = c.execute("DELETE FROM pw_page WHERE state='error' AND status IS NULL AND title_h IS NULL").rowcount
        common.kv_set(c, "pw_late_fixed", 1)
        c.commit()
        log(f"pagewatch: {n} papers that were never really checked put back in the queue")
    # One-time clean-up: during Springer Nature's outage (Dec. 24-29, 2026) its "service unavailable" pages were recorded
    # as refusals. That set the papers aside for 30 days, and could put the whole publisher on the skip list.
    if not common.kv_get(c, "pw_503_fixed"):
        n = c.execute("DELETE FROM pw_page WHERE status>=500 AND title_h IS NULL").rowcount
        n += c.execute("UPDATE pw_page SET checked='2000-01-01T00:00:00' WHERE status>=500").rowcount
        # Nature's robot check is a tiny page titled "Client Challenge" that answers 200, so it was taken for the paper.
        # Left alone, the paper's real title would later look like a title change.
        n += c.execute("DELETE FROM pw_page WHERE title='Client Challenge'").rowcount
        common.kv_set(c, "pw_503_fixed", 1)
        c.commit()
        log(f"pagewatch: {n} papers visited during an outage put back in the queue")
    todo = due(c, "pw_page", per_run)
    log(f"pagewatch: {len(todo)} paper pages due")
    with cf.ThreadPoolExecutor(workers) as ex:
        for i in range(0, len(todo), 48):
            if not b.left(margin):
                break
            for doi, st, code, final, p, pdf_state in ex.map(fetch_page, todo[i:i + 48]):
                if st == "late":
                    continue
                if st in ("blocked", "error"):
                    # An outage says nothing about the paper, so look again in two days, not next month.
                    outage = st == "error" and code is not None and code >= 500
                    seen = (datetime.datetime.utcnow() - datetime.timedelta(days=COLD_DAYS - 2)).isoformat() if outage else now_iso()
                    c.execute("""INSERT INTO pw_page(doi,checked,first_seen,status,state) VALUES(?,?,?,?,?)
                                 ON CONFLICT(doi) DO UPDATE SET checked=excluded.checked, status=excluded.status""",
                              (doi, seen, now_iso(), code, st))
                    continue
                prev = c.execute("""SELECT title, title_h, authors_h, n_authors, pdf_url, pdf_state, banners, data_links,
                                    strikes, pdf_strikes, first_bad, checked, archived, state, final_url
                                    FROM pw_page WHERE doi=?""", (doi,)).fetchone()
                gone = st == "missing" or (p and p["not_found"])
                now = now_iso()
                if prev is None or prev[1] is None:
                    # First proper look: baseline it, and make sure a public copy exists.
                    if gone:
                        already_gone(c, doi, code, now)
                        continue
                    arch = None  # filled in by run_archive, so archiving never slows the page checks
                    c.execute("""INSERT OR REPLACE INTO pw_page(doi,checked,first_seen,status,state,final_url,title,title_h,
                                 authors_h,n_authors,pdf_url,pdf_state,banners,data_links,strikes,pdf_strikes,archived)
                                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,0,?)""",
                              (doi, now, now, code, "ok", final, p["title"][:300], p["title_h"], p["authors_h"],
                               p["n_authors"], p["pdf_url"], pdf_state, json.dumps(p["banners"]),
                               json.dumps(p["data_links"]), arch))
                    for link in p["data_links"]:
                        c.execute("INSERT OR IGNORE INTO pw_data(link,doi,kind,first_seen) VALUES(?,?,?,?)",
                                  (link, doi, link.split(":")[0], now))
                    continue
                (ptitle, ptitle_h, pauth_h, pn_auth, ppdf, ppdf_state, pban, plinks, strikes, pdf_strikes,
                 first_bad, last, archived, pstate, pfinal) = prev
                ev = {"doi_link": f"https://doi.org/{doi}", "archived_before": archived}
                notice = has_notice(c, doi)
                # 1. The page itself went missing.
                if gone:
                    if strikes == 0 or days_since(last) >= CONFIRM_GAP_DAYS:
                        strikes += 1
                    first_bad = first_bad or now
                    c.execute("UPDATE pw_page SET checked=?, status=?, state='missing', strikes=?, first_bad=? WHERE doi=?",
                              (now, code, strikes, first_bad, doi))
                    if strikes >= 2 and not notice and not common.whole_site_gone(c, "pw_page", doi, ("missing", "missing-at-start")):
                        log_change(c, doi, "page", 3, "Paper's page removed, with no notice on record",
                                   {"page_status": code, "first_seen_missing": first_bad, "checks": strikes, "title": ptitle},
                                   ev, "removed-page")
                    continue
                # 2. A banner appeared that no notice explains.
                new_ban = sorted(set(p["banners"]) - set(json.loads(pban or "[]")))
                if new_ban and not notice:
                    log_change(c, doi, "page", 3, "Page now says: " + ", ".join(x.replace("_", " ") for x in new_ban) +
                               ", but no notice is on record", {"new_labels": new_ban, "title": p["title"]},
                               dict(ev, archived_now=wayback_save(final)), "banner:" + ",".join(new_ban))
                # 3. The PDF disappeared.
                if ppdf_state == "ok" and pdf_state in ("missing", "html") and not notice:
                    pdf_strikes = pdf_strikes + 1 if (pdf_strikes == 0 or days_since(last) >= CONFIRM_GAP_DAYS) else pdf_strikes
                    if pdf_strikes >= 2:
                        log_change(c, doi, "page", 2, "Paper's PDF no longer available",
                                   {"pdf_link": ppdf, "now": pdf_state, "title": p["title"]},
                                   dict(ev, archived_pdf=wayback_recent(ppdf, 3650)), "pdf-gone")
                    pdf_state = ppdf_state if pdf_strikes < 2 else pdf_state  # keep the old state until confirmed
                elif pdf_state == "ok":
                    pdf_strikes = 0
                # 4. Title or authors changed on the page.
                if p["is_article"] and not notice and not site_page(c, ptitle_h):
                    if ptitle_h and p["title_h"] and ptitle_h != p["title_h"]:
                        log_change(c, doi, "page", 2, "Title changed on the paper's page",
                                   {"was": ptitle, "now": p["title"]},
                                   dict(ev, archived_now=wayback_save(final)), "title:" + p["title_h"])
                    if pauth_h and p["authors_h"] and pauth_h != p["authors_h"] and p["n_authors"]:
                        log_change(c, doi, "page", 2, "Author list changed on the paper's page",
                                   {"authors_before": pn_auth, "authors_now": p["n_authors"], "title": p["title"]},
                                   dict(ev, archived_now=wayback_save(final)), "authors:" + p["authors_h"])
                links = sorted(set(json.loads(plinks or "[]")) | set(p["data_links"]))
                for link in p["data_links"]:
                    c.execute("INSERT OR IGNORE INTO pw_data(link,doi,kind,first_seen) VALUES(?,?,?,?)",
                              (link, doi, link.split(":")[0], now))
                c.execute("""UPDATE pw_page SET checked=?, status=?, state='ok', final_url=?, title=?, title_h=?,
                             authors_h=?, n_authors=?, pdf_url=COALESCE(?,pdf_url), pdf_state=?, banners=?, data_links=?,
                             strikes=0, pdf_strikes=?, first_bad=NULL WHERE doi=?""",
                          (now, code, final, p["title"][:300], p["title_h"] or ptitle_h, p["authors_h"] or pauth_h,
                           p["n_authors"] or pn_auth, p["pdf_url"], pdf_state,
                           json.dumps(sorted(set(json.loads(pban or "[]")) | set(p["banners"]))),
                           json.dumps(links), pdf_strikes, doi))
            c.commit()
    log(f"pagewatch: pages {dict(c.execute('SELECT state, COUNT(*) FROM pw_page GROUP BY state').fetchall())}; "
        f"Wayback saves this run {_saves['n']}")


def run_archive(c, b, workers=4, limit=1500):
    """Make sure each watched page has a public copy: use a recent Wayback copy if one exists,
    otherwise ask the Wayback Machine to save one (a limited number per run, most important first)."""
    todo = [r[0] for r in c.execute("""SELECT w.doi FROM pw_page w
        LEFT JOIN priority q ON q.doi=w.doi LEFT JOIN prominence p ON p.doi=w.doi JOIN scope s ON s.doi=w.doi
        WHERE w.title_h IS NOT NULL AND w.archived IS NULL
        ORDER BY (q.doi IS NOT NULL OR p.prominent=1) DESC, s.cites DESC LIMIT ?""", (limit,))]
    log(f"pagewatch: {len(todo)} pages without an archived copy")
    need = []
    with cf.ThreadPoolExecutor(workers) as ex:
        for i in range(0, len(todo), 40):
            if not b.left():
                break
            chunk = todo[i:i + 40]
            for doi, url in zip(chunk, ex.map(lambda d: wayback_recent(f"https://doi.org/{d}"), chunk)):
                if url:
                    c.execute("UPDATE pw_page SET archived=? WHERE doi=?", (url, doi))
                else:
                    need.append(doi)
            c.commit()
    for doi in need:
        if not b.left() or _saves["n"] >= MAX_SAVES:
            break
        url = wayback_save(f"https://doi.org/{doi}")
        if url:
            c.execute("UPDATE pw_page SET archived=? WHERE doi=?", (url, doi))
            c.commit()


def run_data(c, b, workers=4):
    cut = (datetime.datetime.utcnow() - datetime.timedelta(days=HOT_DAYS)).isoformat()
    todo = [r[0] for r in c.execute("""SELECT link FROM pw_data WHERE checked IS NULL OR checked<? OR strikes>0
                                       ORDER BY strikes DESC, checked IS NOT NULL, checked LIMIT 3000""", (cut,))]
    log(f"pagewatch: {len(todo)} linked datasets due")
    with cf.ThreadPoolExecutor(workers) as ex:
        for i in range(0, len(todo), 40):
            if not b.left():
                break
            for link, (st, fp, ver) in zip(todo[i:i + 40], ex.map(check_data, todo[i:i + 40])):
                doi, pst, pfp, pver, strikes, first_bad, last = c.execute(
                    "SELECT doi, state, fp, version, strikes, first_bad, checked FROM pw_data WHERE link=?", (link,)).fetchone()
                now = now_iso()
                if st in ("blocked", "error", "late"):
                    continue
                kind, ident = link.split(":", 1)
                url = {"osf": f"https://osf.io/{ident}", "zenodo": f"https://zenodo.org/records/{ident}",
                       "figshare": f"https://figshare.com/articles/dataset/{ident}"}[kind]
                if pst is None:  # first look
                    c.execute("UPDATE pw_data SET checked=?, state=?, fp=?, version=? WHERE link=?", (now, st, fp, ver, link))
                    if st == "ok" and not wayback_recent(url):
                        wayback_save(url)
                    continue
                if st in ("gone", "private") and pst == "ok":
                    if strikes == 0 or days_since(last) >= CONFIRM_GAP_DAYS:
                        strikes += 1
                    first_bad = first_bad or now
                    c.execute("UPDATE pw_data SET checked=?, strikes=?, first_bad=? WHERE link=?", (now, strikes, first_bad, link))
                    if strikes >= 2:
                        c.execute("UPDATE pw_data SET state=? WHERE link=?", (st, link))
                        if not has_notice(c, doi):
                            log_change(c, doi, "data", 3, f"Linked data {'deleted' if st == 'gone' else 'made private'}",
                                       {"data_link": url, "first_seen_missing": first_bad, "checks": strikes},
                                       {"doi_link": f"https://doi.org/{doi}", "archived_copy": wayback_recent(url, 3650)},
                                       f"data-{st}:{link}")
                    continue
                if st == "ok" and pst == "ok" and pfp and fp and fp != pfp and not has_notice(c, doi):
                    log_change(c, doi, "data", 1, "Linked data changed after publication",
                               {"data_link": url, "version_before": pver, "version_now": ver},
                               {"doi_link": f"https://doi.org/{doi}", "archived_before": wayback_recent(url, 3650),
                                "archived_now": wayback_save(url)}, f"data-changed:{link}:{fp}")
                c.execute("UPDATE pw_data SET checked=?, state=?, fp=?, version=?, strikes=0, first_bad=NULL WHERE link=?",
                          (now, st, fp or pfp, ver or pver, link))
            c.commit()
    log(f"pagewatch: data {dict(c.execute('SELECT state, COUNT(*) FROM pw_data GROUP BY state').fetchall())}")


def run(minutes):
    c = db()
    c.executescript(SCHEMA)
    c.execute("CREATE TABLE IF NOT EXISTS main.priority(doi TEXT PRIMARY KEY, score REAL, why TEXT) WITHOUT ROWID")
    c.execute("""CREATE TABLE IF NOT EXISTS main.prominence(doi TEXT PRIMARY KEY, checked TEXT, cites INTEGER,
                 authors TEXT, top_author TEXT, top_h INTEGER, prominent INTEGER) WITHOUT ROWID""")
    end = time.time() + 60 * minutes
    try:  # research data: Harvard Dataverse and the dataset register
        import datawatch
        datawatch.run(c, minutes * 0.4)
        minutes = max(2, (end - time.time()) / 60)
    except Exception as e:
        log(f"datawatch: {type(e).__name__}: {e}")
    run_handles(c, Budget(minutes * 0.2))
    run_pages(c, Budget(max(0.5, min(minutes * 0.5, (end - time.time()) / 60 - 1))))
    run_archive(c, Budget(max(0.5, min(minutes * 0.15, (end - time.time()) / 60 - 1))))
    run_data(c, Budget(max(0.5, (end - time.time()) / 60 - 0.5)))
    c.commit()


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 25)
