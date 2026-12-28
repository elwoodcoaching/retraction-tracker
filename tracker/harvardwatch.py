"""Harvard Dataverse watch: compare the repository before and after its December 2026 outage.

BEFORE (collected while the site is down, from places Harvard doesn't run, then frozen):
  nih   The NIAID Data Ecosystem's copy of Harvard's catalog: datasets, their file lists and the version it saw.
  dc    DataCite, the DOI registry: title, authors, version, whether it was open, and the size and format of the files. (dcf: files with a DOI of their own)
  wb    Wayback Machine copies of dataset pages: file fingerprints (MD5 and UNF) as Harvard displayed them. Slow, so the
        most-cited datasets come first and the rest follow over many runs.

AFTER (starts by itself once the site answers):
  1. List every dataset. Anything in the frozen copies but not here is looked up directly, twice, a week apart.
  2. Read the full version history of each dataset, archived pages first and then the most cited, and compare it with all three copies.
     Harvard's software is asked what became of any version that is no longer public, so open withdrawals are not mistaken for deletions.
  3. List every file with its fingerprint, about once a week, to catch changes that come later.
All the while, the DOI registry is asked which Harvard records have been edited since the outage began.

What counts as a finding is a change the repository's own version history does not explain. Whatever is found absent or different has to be
found again days later, because the site is coming back in stages. If too many datasets show the same thing at once, all are held.
Findings are leads for a person to check. Only counts are published (data/integrity/harvard.json), with checksums of the frozen copies
so that anyone can confirm they weren't changed later. What this cannot see is a change that no outside copy recorded beforehand.

Usage: python harvardwatch.py MINUTES
"""
import base64
import collections
import csv
import datetime
import gzip
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib

import common
import pagewatch
from common import Budget, log, now_iso

HERE = os.path.dirname(os.path.abspath(__file__))
SITE = os.environ.get("TRACKER_SITE_DATA", "data/integrity")
SEED = os.path.join(HERE, "seed", "harvard-dataverse-2026-12-26.csv.gz")
DV = os.environ.get("HW_DATAVERSE", "https://dataverse.harvard.edu")
DC = os.environ.get("HW_DATACITE", "https://api.datacite.org")
NIH = os.environ.get("HW_NIH", "https://api.data.niaid.nih.gov")
WB = os.environ.get("HW_WAYBACK", "https://web.archive.org")
TOKEN = os.environ.get("DATAVERSE_TOKEN", "").strip()
OUTAGE = os.environ.get("HW_OUTAGE", "2026-12-22")      # first day of the outage
PAUSE = float(os.environ.get("HW_PAUSE", "1"))          # 0 in tests
PAGE = int(os.environ.get("HW_PAGE", "1000"))
RECENT = "2026-11-01"
CONFIRM_DAYS = 7
AGAIN_DAYS = float(os.environ.get("HW_AGAIN", "3"))
# Harvard is coming back a piece at a time, so something absent today may be there tomorrow. These have to be seen twice, days apart.
TWICE = ("file-gone", "version-gone", "version-skipped", "rolled-back", "same-version", "size", "title", "authors", "locked")
RESWEEP_DAYS = 6
HOLD_SHARE, HOLD_MIN = 0.05, 20
KIND_MAX = 300
KIND_SHARE = 0.02                                       # one kind of finding in more datasets than this is a pattern, not leads
UA = "AsturiasProject-DatasetWatch/1.0 (+https://asturiasproject.com; research@asturiasproject.com)"

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS nih(doi TEXT PRIMARY KEY, title TEXT, modified TEXT, seen TEXT, files TEXT, version TEXT, more BLOB) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS dc(doi TEXT PRIMARY KEY, title TEXT, version TEXT, sizes TEXT, updated TEXT, created TEXT, authors TEXT, about TEXT, formats TEXT, access TEXT, more BLOB) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS dcf(pid TEXT PRIMARY KEY, name TEXT, size TEXT, format TEXT, version TEXT, updated TEXT, access TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS wb(doi TEXT PRIMARY KEY, cites INTEGER, checked TEXT, state TEXT, ts TEXT, version TEXT,
  files TEXT, compared TEXT, tries INTEGER DEFAULT 0) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS live(doi TEXT PRIMARY KEY, title TEXT, version TEXT, updated TEXT, n_files INTEGER, first_seen TEXT,
  sweep INTEGER, looked TEXT, strikes INTEGER DEFAULT 0, last_strike TEXT, state TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS lf(fid INTEGER PRIMARY KEY, doi TEXT, name TEXT, ck TEXT, size INTEGER, sweep INTEGER);
CREATE INDEX IF NOT EXISTS lf_doi ON lf(doi);
CREATE TABLE IF NOT EXISTS cmp(doi TEXT PRIMARY KEY, prints INTEGER, sizes INTEGER) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS suspect(doi TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS found(kind TEXT, doi TEXT, key TEXT, day TEXT, severity INTEGER, summary TEXT, detail TEXT, evidence TEXT,
  sent INTEGER DEFAULT 0, sure INTEGER DEFAULT 0, PRIMARY KEY(kind, doi, key));
"""


def conn():
    os.makedirs(common.STATE_DIR, exist_ok=True)
    d = sqlite3.connect(os.path.join(common.STATE_DIR, "harvard.sqlite"), timeout=60)
    d.executescript(SCHEMA)
    if "sure" not in [x[1] for x in d.execute("PRAGMA table_info(found)")]:
        d.execute("ALTER TABLE found ADD COLUMN sure INTEGER DEFAULT 0")
    if "tries" not in [x[1] for x in d.execute("PRAGMA table_info(wb)")]:        # these three: made by an earlier version of this file
        d.execute("ALTER TABLE wb ADD COLUMN tries INTEGER DEFAULT 0")
        d.execute("UPDATE wb SET checked=NULL WHERE state='page'")               # read again, now that data-file fingerprints are kept too
    for table, last, name in (("dc", "more", "dc"), ("nih", "more", "nih")):
        if last not in [x[1] for x in d.execute(f"PRAGMA table_info({table})")]:
            d.executescript(f"DROP TABLE {table}; DELETE FROM kv WHERE k IN ('{name}','frozen:{name}','queued:{name}','{name}_expected');"
                            + ("DROP TABLE IF EXISTS dcf;" if table == "dc" else "") + SCHEMA)
    if os.path.exists(SEED) and not kget(d, "seeded"):
        with gzip.open(SEED, "rt", encoding="utf-8", newline="") as f:
            d.executemany("INSERT OR IGNORE INTO wb(doi,cites) VALUES(?,?)",
                          ((r["doi"], int(r["cited_by"] or 0)) for r in csv.DictReader(f)))
        kset(d, "seeded", now_iso())
        d.commit()
    return d


def kget(d, k, default=None):
    r = d.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else default


def kset(d, k, v):
    d.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, json.dumps(v)))


def nap(s):
    time.sleep(s * PAUSE)


def ask(url, timeout=120, accept="application/json"):
    """(status, final address, body). Status 0 means no answer."""
    left = common._left()
    if left is not None:
        if left < 6:
            return 0, url, b""
        timeout = max(5, min(timeout, left - 3))
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
        if TOKEN and url.startswith(DV + "/api/"):
            req.add_unredirected_header("X-Dataverse-key", TOKEN)      # goes to Harvard only, even if the page redirects
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.geturl(), r.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, url, e.read(200_000)
        except Exception:
            return e.code, url, b""
    except Exception:
        return 0, url, b""


def ask_json(url, tries=4, **kw):
    for k in range(tries):
        st, _, body = ask(url, **kw)
        if st == 200:
            try:
                j = json.loads(body)
                if isinstance(j, dict):
                    return j
            except ValueError:
                pass                                  # half an answer, or an error page: ask again
        if st in (400, 401, 403, 404, 410):
            return None
        nap(5 * 2 ** k)
    return None


def nd(x):
    """A DOI in one form, or None if it isn't a Harvard dataset (files have a longer DOI)."""
    x = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", (x or "").strip().lower())
    return x if x.startswith("10.7910/") and x.count("/") == 2 else None


def oneline(t, n=300):
    return " ".join(str(t or "").split())[:n]


# ---------------------------------------------------------------- before

def pack(x):
    """Everything else the record says, kept small. Not compared yet; saved because it can't be collected later."""
    x = {k: v for k, v in x.items() if v}
    return zlib.compress(json.dumps(x, ensure_ascii=False, sort_keys=True).encode(), 9) if x else None


def freeze(d, name, sql):
    """Record a checksum of a finished copy. From then on it is never written again."""
    h, n = hashlib.sha256(), 0
    for row in d.execute(sql):
        h.update(json.dumps([x.hex() if isinstance(x, bytes) else x for x in row], ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
        n += 1
    kset(d, f"frozen:{name}", {"on": now_iso(), "records": n, "sha256": h.hexdigest()})
    d.commit()
    log(f"harvard: {name} copy finished and frozen, {n} records")


NIH_MORE = ("description", "author.name", "license", "datePublished", "dateCreated", "citation", "funding", "keywords")


def save_nih(d, b):
    """All of it, also the datasets without a file list and the few it knows from elsewhere (those are skipped: they aren't Harvard's)."""
    if kget(d, "frozen:nih"):
        return
    q = urllib.parse.urlencode({"q": 'includedInDataCatalog.name:"Harvard Dataverse"', "fetch_all": "true",
                                "fields": "identifier,name,dateModified,distribution,includedInDataCatalog.versionDate," + ",".join(NIH_MORE)})
    j, got, bad = ask_json(f"{NIH}/v1/query?{q}"), 0, 0
    total = (j or {}).get("total") or 0
    while j and j.get("hits") and b.left(15):
        rows = []
        for h in j["hits"]:
            doi = nd(h.get("identifier")) or nd((h.get("_id") or "").replace("dataverse_", "").replace("_", "/"))
            if not doi:
                bad += 1
                continue
            dist = h.get("distribution") or []
            files = []
            for f in dist if isinstance(dist, list) else [dist]:
                if not isinstance(f, dict):
                    continue
                u = str(f.get("contentUrl") or f.get("@id") or "")
                m = re.search(r"/datafile/(\d+)", u)
                files.append([str(f.get("name") or ""), m.group(1) if m else re.sub(r"^https?://doi\.org/", "", u).lower()])
            cat = h.get("includedInDataCatalog") or {}
            cat = cat[0] if isinstance(cat, list) else cat
            ver = re.search(r"/versions/(\d+\.\d+)/", json.dumps(h.get("license") or ""))        # its license link names the version it saw
            rows.append((doi, oneline(h.get("name")), h.get("dateModified"), cat.get("versionDate"), json.dumps(sorted(files)), ver.group(1) if ver else None,
                         pack({k: h.get(k.split(".")[0]) for k in NIH_MORE})))
        d.executemany("INSERT OR REPLACE INTO nih VALUES(?,?,?,?,?,?,?)", rows)
        d.commit()
        got += len(j["hits"])
        j = ask_json(f"{NIH}/v1/query?" + urllib.parse.urlencode({"scroll_id": j["_scroll_id"]})) if j.get("_scroll_id") and got < total else None
        nap(0.3)
    log(f"harvard: NIH copy {got} of {total} read ({bad} not datasets of Harvard's own)")
    if total and got >= total * 0.995:
        freeze(d, "nih", "SELECT * FROM nih ORDER BY doi")


DC_MORE = ("contributors", "subjects", "publicationYear", "relatedIdentifiers", "fundingReferences", "dates")
DC_FIELDS = "doi,titles,version,sizes,updated,created,creators,descriptions,formats,rightsList," + ",".join(DC_MORE)


def dc_first(query):
    return f"{DC}/dois?" + urllib.parse.urlencode({"prefix": "10.7910", "query": query, "page[cursor]": 1, "page[size]": min(PAGE, 500),
                                                   "fields[dois]": DC_FIELDS, "disable-facets": "true"})


CURSOR = re.compile(r"(page(?:%5B|\[)cursor(?:%5D|\])=)([^&]*)")
SIZE = re.compile(r"(page(?:%5B|\[)size(?:%5D|\])=)(\d+)")


def dc_page(url, seen=0):
    """One page of the DOI registry: (page, next address or None at the true end).
    When busy, the registry answers with an error, or with a page that quietly lacks rows, sometimes without a link to the next one,
    which looks just like the end of the list. So a page is taken as complete only if it is full or brings us to the announced total."""
    best = None
    for k in range(7):
        if "disable-facets" not in url:
            url += "&disable-facets=true"                # its own "next" links leave this out, and it halves the wait
        size = int(SIZE.search(url).group(2)) if SIZE.search(url) else PAGE
        j = ask_json(url, tries=1)
        if j and isinstance(j.get("data"), list):
            if best is None or len(j["data"]) > len(best["data"]):
                best = j
            total = (j.get("meta") or {}).get("total") or 0
            if len(best["data"]) >= size or (total and seen + len(best["data"]) >= total):
                break
        elif k and best is None:
            url = SIZE.sub(lambda m: m.group(1) + str(max(50, size // 2)), url)
        nap(4 * (k + 1))
    if not best:
        return None, url
    rows, total = best["data"], (best.get("meta") or {}).get("total") or 0
    following = (best.get("links") or {}).get("next")
    if rows and not following and seen + len(rows) < total * 0.998:      # not the end: carry on from the last row we have
        a = rows[-1].get("attributes") or {}
        try:
            ms = int(datetime.datetime.fromisoformat(a["created"].replace("Z", "+00:00")).timestamp() * 1000)
            mark = base64.urlsafe_b64encode(f"{ms},{rows[-1]['id']}".encode()).decode().rstrip("=")
            following = CURSOR.sub(lambda m: m.group(1) + mark, url)
        except (KeyError, ValueError, AttributeError):
            pass
    if following:
        following = SIZE.sub(lambda m: m.group(1) + str(min(PAGE, 500)), following)      # back to full helpings after a small one
    return best, following if rows else None


def dc_access(a):
    """"open" only if none of the files were locked: that is how Harvard's software fills it in. Or "restricted", "closed", None."""
    m = re.search(r"info:eu-repo/semantics/(open|restricted|closed)Access", json.dumps(a.get("rightsList") or []))
    return m.group(1) if m else None


def dc_row(x):
    a = x.get("attributes") or {}
    t = a.get("titles") or []
    sizes, formats = [str(s) for s in a.get("sizes") or []], [str(f) for f in a.get("formats") or []]
    return (nd(x.get("id")), oneline(t[0].get("title") if t else ""), a.get("version"), json.dumps(sizes), a.get("updated"), a.get("created"),
            json.dumps([oneline(c.get("name"), 200) for c in a.get("creators") or [] if c.get("name")], ensure_ascii=False),
            oneline(" ".join(str(x.get("description") or "") for x in a.get("descriptions") or []), 4000),
            json.dumps(formats) if len(formats) == len(sizes) else None, dc_access(a),
            pack({"rightsList": a.get("rightsList"), **{k: a.get(k) for k in DC_MORE},
                  "contributors": [[c.get("name"), c.get("contributorType")] for c in a.get("contributors") or []]}))


def dc_file(x):
    """Some files have a registry record of their own, which gives that one file's exact size."""
    a, pid = x.get("attributes") or {}, (x.get("id") or "").lower()
    if not pid.startswith("10.7910/") or pid.count("/") != 3 or len(a.get("sizes") or []) != 1:
        return None
    t = a.get("titles") or [{}]
    return pid, oneline(t[0].get("title")), str(a["sizes"][0]), (a.get("formats") or [None])[0], a.get("version"), a.get("updated"), dc_access(a)


def save_dc(d, b):
    if kget(d, "frozen:dc"):
        return
    s = kget(d, "dc") or {"next": None, "seen": 0}
    url = s["next"] or dc_first("version:*")
    while url and b.left(150):
        j, following = dc_page(url, s["seen"])
        if not j:
            s["fails"] = s.get("fails", 0) + 1
            if s["fails"] >= 3:                  # the bookmark has expired: start again, keeping what we have
                s = {"next": None, "seen": 0, "passes": s.get("passes", 0)}
            kset(d, "dc", s)
            d.commit()
            return
        rows = [r for r in map(dc_row, j.get("data") or []) if r[0]]
        d.executemany("INSERT OR IGNORE INTO dc VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
        d.executemany("INSERT OR IGNORE INTO dcf VALUES(?,?,?,?,?,?,?)", [r for r in map(dc_file, j.get("data") or []) if r])
        url = following
        s = {"next": url, "seen": s["seen"] + len(j.get("data") or []), "total": (j.get("meta") or {}).get("total") or s.get("total"), "passes": s.get("passes", 0)}
        kset(d, "dc", s)
        d.commit()
        nap(0.5)
    log(f"harvard: DataCite {s['seen']} of {s.get('total')} read")
    if not url and s["seen"]:
        kset(d, "dc_expected", {"registry_says": s.get("total"), "last_pass_read": s["seen"], "passes": s["passes"] + 1})
        if s["seen"] >= (s.get("total") or 1) * (0.998 if s["passes"] < 2 else 0.98):
            freeze(d, "dcf", "SELECT * FROM dcf ORDER BY pid")
            freeze(d, "dc", "SELECT * FROM dc ORDER BY doi")
        else:                                        # rows went missing: read it all again, adding to what we have. Never freeze a stump.
            kset(d, "dc", {"next": None, "seen": 0, "passes": s["passes"] + 1})
            d.commit()
            log("harvard: the DOI registry left rows out; it will be read again")


def registry_edits(d, b):
    """Harvard records edited at the DOI registry since the outage began, compared with the frozen copy."""
    if not kget(d, "frozen:dc"):
        return
    url = dc_first(f"version:* AND updated:[{OUTAGE}T00:00:00Z TO *]")
    n = odd = 0
    while url and b.left(150):
        j, url = dc_page(url, n)
        if not j:
            return
        for x in j.get("data") or []:
            doi, title, ver, sizes, upd, _, authors, *_ = dc_row(x)
            old = doi and d.execute("SELECT title,version,sizes,authors FROM dc WHERE doi=?", (doi,)).fetchone()
            n += 1
            if not old or old[1] != ver:
                continue                          # new, or a newer version is on record
            lost = minus(json.loads(old[2]), json.loads(sizes))
            names = lambda j: sorted(map(plain, json.loads(j or "[]")))
            words = plain(title) != plain(old[0]) or names(authors) != names(old[3])
            if lost or words:                     # sizes alone can shift when the software that registers them is upgraded
                odd += 1
                found(d, "registry" if words else "registry-sizes", doi, f"{ver}:{upd}", 2 if words else 1, "The DOI record changed with no new version",
                      {"version": ver, "title_before": old[0], "title_now": title, "authors_before": old[3], "authors_now": authors, "file_sizes_before_only": lost[:20], "changed": upd},
                      {"registry_history": f"https://api.datacite.org/dois/{doi}/activities"})
    kset(d, "registry_edits", {"on": now_iso()[:10], "edited_since_outage": n, "same_version_changes": odd})
    d.commit()
    log(f"harvard: {n} DOI records edited since the outage began, {odd} without a new version")


def minus(a, b):
    """What is in list a and not in list b, counting repeats."""
    c = collections.Counter(map(str, a))
    c.subtract(collections.Counter(map(str, b)))
    return sorted(k for k, v in c.items() for _ in range(max(0, v)))


def fold(t):
    """Lower case, without markup or accents. The same name can be stored with its accents built in or attached, and must still match."""
    t = html.unescape(html.unescape(re.sub(r"<[^>]+>", "", t or "")))
    return "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c)).lower()


def plain(t):
    return re.sub(r"[\W_]+", "", fold(t))


def stem(name):
    """A file name without its ending: converting a data file turns survey.csv into survey.tab, and back."""
    return plain(re.sub(r"\.\w{1,8}$", "", name or ""))


MARK = re.compile(r"MD5:\s*([0-9a-f]{32})|(UNF:\d+(?::[A-Z0-9,]+)?:[A-Za-z0-9+/]{22}==)(\s*\[fileUNF\])?")
FLINK = re.compile(r'<a\b[^>]*href="[^"]*file\.xhtml\?([^"]*)"[^>]*>(.*?)</a>', re.I | re.S)
VER = re.compile(r"\bVersion\s+(\d+\.\d+)\b")
WHOLE = "(all data files together)"


def parse_page(t):
    """(version, [[file name, file id, fingerprint], ...]) from a Harvard dataset page. Each fingerprint belongs to the file link before it.
    Ordinary files show an MD5. Spreadsheet-like data files show a UNF, a fingerprint of the values in them, and the citation carries
    one UNF for all of those together, which covers even the files beyond the first ten that a page lists."""
    v = re.search(r"file\.xhtml\?[^\"]*?version=(\d+\.\d+)", t) or VER.search(t)
    links = []
    for m in FLINK.finditer(t):
        q = html.unescape(m.group(1))
        name = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", m.group(2))).split())
        if name and "toolType=" not in q:
            i = re.search(r"fileId=(\d+)", q) or re.search(r"persistentId=(?:doi:|doi%3A)?([^&]+)", q, re.I)
            links.append((m.start(), name, urllib.parse.unquote(i.group(1)).lower() if i else ""))
    out, k, whole = [], 0, None
    for m in MARK.finditer(t):
        if m.group(3):
            whole = whole or m.group(2)
            continue
        while k < len(links) and links[k][0] < m.start():
            k += 1
        row = [links[k - 1][1], links[k - 1][2], (m.group(1) or m.group(2))] if k else None
        if row and row not in out:
            out.append(row)
    return (v.group(1) if v else None), out + ([[WHOLE, "", whole]] if whole else [])


BUSY = (0, 202, 429, 500, 502, 503, 504)      # "come back later", as opposed to "there is nothing here"


def everyone(d):
    """Put every dataset that either copy knows on the list to be looked at. The most cited are already at the front of it."""
    for name, rank in (("nih", 0), ("dc", -1)):
        if kget(d, f"frozen:{name}") and not kget(d, f"queued:{name}"):
            d.execute(f"INSERT OR IGNORE INTO wb(doi,cites) SELECT doi,{rank} FROM {name}")
            kset(d, f"queued:{name}", now_iso())
    d.commit()


def save_wayback(d, b):
    """Archived dataset pages, most-cited datasets first. The archive turns fast visitors away, so this goes slowly and backs off."""
    everyone(d)
    day = OUTAGE.replace("-", "")
    todo = d.execute("SELECT doi FROM wb WHERE checked IS NULL AND tries<8 ORDER BY tries, cites DESC, doi LIMIT 20000").fetchall()
    if not todo:                                 # everything has been asked once: ask again, once, where the answer was "no copies"
        d.execute("UPDATE wb SET checked=NULL, tries=1 WHERE state='none' AND tries=0")
        d.commit()
    n = kept = busy = 0
    for (doi,) in todo:
        if not b.left(40):
            break
        page = "https://dataverse.harvard.edu/dataset.xhtml?persistentId=doi:" + doi.upper()
        st, _, body = ask(f"{WB}/cdx/search/cdx?" + urllib.parse.urlencode(
            [("url", page), ("fl", "timestamp,original"), ("filter", "statuscode:200"), ("filter", "mimetype:text/html"), ("to", day), ("limit", "-3")]), timeout=60, accept="*/*")
        rows, busy_now = None, st in BUSY
        if st == 200:
            text = body.decode("utf-8", "replace").strip()
            stamps = [x.split() for x in text.splitlines() if re.match(r"\d{14} http", x)]
            if stamps or not text:                        # anything else is an error page, not an answer
                rows = ("none", None, None, None)
            for ts, saved in reversed(stamps):
                nap(2)
                st, where, raw = ask(f"{WB}/web/{ts}id_/{saved}", accept="text/html")
                if st in BUSY:
                    rows, busy_now = None, True
                    break
                rows = ("unreadable", ts, None, None)
                got = re.search(r"/web/(\d{14})", where)      # the archive may answer with a neighboring copy
                if st != 200 or (got and got.group(1) >= day):
                    continue
                try:
                    v, files = parse_page((gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw).decode("utf-8", "replace"))
                except (OSError, EOFError):
                    continue
                if v:                                        # otherwise a robot check or an error page: try the one before
                    rows = ("page", got.group(1) if got else ts, v, json.dumps(files))
                    break
        tries = d.execute("SELECT tries FROM wb WHERE doi=?", (doi,)).fetchone()[0]
        if rows and rows[0] == "unreadable" and tries < 3:
            rows = None                                   # perhaps only this time; settle for "unreadable" on the fourth try
        if rows is None:
            # to the back of the line, so that one stubborn page can't hold up the rest
            d.execute("UPDATE wb SET tries=tries+1 WHERE doi=?", (doi,))
            d.commit()
            busy += busy_now
            if busy >= 8:
                log("harvard: the archive is turning us away; the rest waits for the next run")
                break
            if busy_now:
                nap(min(30 * 2 ** (busy - 1), 480) if b.left(520) else 20)
            continue
        busy = max(0, busy - 1)
        d.execute("UPDATE wb SET checked=?,state=?,ts=?,version=?,files=?,compared=CASE WHEN ?='page' THEN NULL ELSE compared END WHERE doi=?", (now_iso(), *rows, rows[0], doi))
        d.commit()
        n += 1
        kept += rows[0] == "page"
        nap(3)
    log(f"harvard: archive checked for {n} datasets, {kept} pages kept")


# ---------------------------------------------------------------- after

def is_up():
    """"yes", "down", or "refusing us": a site that is back but turns scripts away must not be mistaken for an outage."""
    for k in range(3):
        st, _, body = ask(f"{DV}/api/info/version", timeout=40)
        try:
            if st == 200 and json.loads(body).get("status") == "OK":
                return "yes"
        except (ValueError, AttributeError):
            pass
        nap(10)
    return "refusing us" if st in (202, 401, 403, 405, 429) else "down"


def search(kind, start, size=None):
    """One page of the site's own list. Sorted by name, so that a new upload doesn't shift the pages much."""
    j = ask_json(f"{DV}/api/search?" + urllib.parse.urlencode({"q": "*", "type": kind, "per_page": size or PAGE, "start": start,
                                                              "sort": "name", "order": "asc", "fq": "isHarvested:false"}), timeout=180)
    x = (j or {}).get("data") if (j or {}).get("status") == "OK" else None
    return (x.get("items") or [], x.get("total_count") or 0) if x else None


seen_now = set()


def found(d, kind, doi, key, severity, summary, detail, evidence=None):
    seen_now.add((kind, key))
    d.execute("INSERT OR IGNORE INTO found(kind,doi,key,day,severity,summary,detail,evidence,sure) VALUES(?,?,?,?,?,?,?,?,?)",
              (kind, doi, key, now_iso()[:10], severity, summary, json.dumps(detail),
               json.dumps({"doi_link": f"https://doi.org/{doi}", **(evidence or {})}), kind not in TWICE))


def second_look(d, doi):
    """After a dataset has been compared again: keep what is still true, drop what is not."""
    for kind, key, day in d.execute("SELECT kind,key,day FROM found WHERE doi=? AND sure=0", (doi,)).fetchall():
        if (kind, key) not in seen_now:
            d.execute("DELETE FROM found WHERE doi=? AND kind=? AND key=?", (doi, kind, key))
            kset(d, "cleared", (kget(d, "cleared") or 0) + 1)
        elif age(day) >= AGAIN_DAYS:
            d.execute("UPDATE found SET sure=1 WHERE doi=? AND kind=? AND key=?", (doi, kind, key))


def sweep(d, b, kind):
    """Read the whole list, resuming where the last run stopped. True when a full pass has just finished."""
    s = kget(d, f"sweep:{kind}") or {"n": 1, "start": 0, "on": now_iso()}
    if s.get("done"):
        if age(s["done"]) < RESWEEP_DAYS:
            return False
        s = {"n": s["n"] + 1, "start": 0, "on": now_iso()}
    total = None
    while b.left(30):
        r = search(kind, s["start"])
        if r is None and b.left(200):
            r = search(kind, s["start"], max(1, PAGE // 5))         # a smaller helping, in case the page was too much to ask
        if r is None:
            log(f"harvard: the {kind} list stopped answering at {s['start']}")
            s["stuck"] = s.get("stuck", 0) + 1
            if s["stuck"] >= 6 and s["start"]:       # it may never go deeper than this: close the pass as partial, so the next can recheck
                s.update(done=now_iso(), partial=True)
            kset(d, f"sweep:{kind}", s)
            break
        s["stuck"] = 0
        items, total = r
        now = now_iso()
        for x in items:
            if kind == "dataset":
                doi = nd(x.get("global_id"))
                if doi:
                    d.execute("""INSERT INTO live(doi,title,version,updated,n_files,first_seen,sweep,state) VALUES(?,?,?,?,?,?,?,'ok')
                        ON CONFLICT(doi) DO UPDATE SET title=excluded.title,version=excluded.version,updated=excluded.updated,
                        n_files=excluded.n_files,sweep=excluded.sweep,state='ok',strikes=0,last_strike=NULL""",
                              (doi, oneline(x.get("name")), f"{x.get('majorVersion')}.{x.get('minorVersion')}",
                               x.get("updatedAt"), x.get("fileCount"), now, s["n"]))
            else:
                doi, fid = nd(x.get("dataset_persistent_id")), x.get("file_id")
                ck = x.get("md5") or (x.get("checksum") or {}).get("value")
                kindck = "MD5" if x.get("md5") else (x.get("checksum") or {}).get("type")
                if not (doi and fid and ck):
                    continue
                ck = f"{kindck}:{ck}".lower()
                old = d.execute("SELECT ck,name FROM lf WHERE fid=?", (int(fid),)).fetchone()
                if old and old[0] != ck and old[0].split(":")[0] == ck.split(":")[0]:
                    # a file keeps its number for life, so new contents under an old number is never routine
                    found(d, "same-file", doi, f"{fid}:{ck}", 3, "A data file's contents changed without a new file being logged",
                          {"file": x.get("name"), "file_id": fid, "fingerprint_before": old[0], "fingerprint_now": ck})
                d.execute("INSERT OR REPLACE INTO lf VALUES(?,?,?,?,?,?)", (int(fid), doi, x.get("name"), ck, x.get("size_in_bytes"), s["n"]))
        s["start"] += len(items)
        s["total"] = total
        if not total:                            # an empty list is a fault, not an empty repository
            break
        if s["start"] >= total:
            s["done"] = now
        kset(d, f"sweep:{kind}", s)
        d.commit()
        if s.get("done"):
            break
        if not items:
            break
        nap(1)
    log(f"harvard: {kind} list, pass {s['n']}: {s['start']} of {s.get('total')}")
    return bool(s.get("done"))


def age(day):
    return (datetime.datetime.utcnow() - datetime.datetime.fromisoformat(day[:19].rstrip("Z"))).total_seconds() / 86400


REFUSED = (202, 401, 403, 429)       # the site is asking us to go away or slow down
answer = {"status": 200}


def versions(doi):
    """Every published version of a dataset, newest first. Or 'missing' (no such dataset), 'withdrawn' (it exists but no version is
    public, which is what an open withdrawal with a notice page looks like), or None if the site gave no clear answer."""
    st, _, body = ask(f"{DV}/api/datasets/:persistentId/versions?persistentId=" + urllib.parse.quote(f"doi:{doi.upper()}", safe=":/"))
    answer["status"] = st
    try:
        j = json.loads(body)
    except ValueError:
        return None
    if not isinstance(j, dict):
        return None
    if st in (404, 410) and j.get("status") == "ERROR":
        return "missing"
    if st != 200 or j.get("status") != "OK" or not isinstance(j.get("data"), list):
        return None
    out = [v for v in j["data"] if (v.get("versionState") or "RELEASED").upper() == "RELEASED"]
    return out or "withdrawn"


def version_state(doi, ver):
    """What became of a version that isn't in the public history: {"state": "withdrawn", ...} with the reason given, "missing", or None if unclear."""
    st, _, body = ask(f"{DV}/api/datasets/:persistentId/versions/{ver}?" + urllib.parse.urlencode(
        {"persistentId": f"doi:{doi.upper()}", "excludeFiles": "true", "excludeMetadataBlocks": "true", "includeDeaccessioned": "true"}, safe=":/"))
    nap(1)
    try:
        j = json.loads(body)
    except ValueError:
        return None
    v = j.get("data") if isinstance(j, dict) else None
    if st == 200 and isinstance(v, dict):
        if (v.get("versionState") or "").upper() == "DEACCESSIONED":
            return {"state": "withdrawn", "reason": v.get("deaccessionNote") or v.get("versionNote"), "last_updated": v.get("lastUpdateTime")}
        return {"state": "public"}
    return {"state": "missing"} if st == 404 and isinstance(j, dict) and j.get("status") == "ERROR" else None


def skipped(vs):
    """Version numbers that must have existed but aren't in the public history: with 1.0 and 3.0 there was a 2.0."""
    have = {numbers(vnum(v)) for v in vs if numbers(vnum(v))}
    out = []
    for major in range(1, max(have)[0] + 1 if have else 1):
        minors = [m for a, m in have if a == major]
        out += [f"{major}.{m}" for m in range(0, max(minors) + 1 if minors else 1) if (major, m) not in have]
    return out[:20]


def numbers(v):
    """(4, 0) from "4.0", or None for a draft."""
    m = re.fullmatch(r"(\d+)\.(\d+)", v or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def vnum(v):
    return f"{v.get('versionNumber')}.{v.get('versionMinorNumber')}"


TAB = "text/tab-separated-values"


def vfiles(v):
    out = []
    for f in v.get("files") or []:
        x = f.get("dataFile") or {}
        ck = x.get("checksum") or ({"type": "MD5", "value": x["md5"]} if x.get("md5") else {})
        out.append({"id": str(x.get("id")), "pid": re.sub(r"^doi:", "", (x.get("persistentId") or "").lower()), "name": f.get("label") or x.get("filename") or "",
                    "type": (ck.get("type") or "").upper(), "ck": (ck.get("value") or "").lower(), "store": x.get("storageIdentifier") or "",
                    "size": "" if x.get("filesize") in (None, -1) else str(x["filesize"]), "size0": str(x.get("originalFileSize") or ""), "made": x.get("creationDate") or "", "unf": x.get("UNF") or "",
                    "locked": bool(f.get("restricted") or x.get("restricted"))})
    return out


STORE = re.compile(r"(?:^|[:/])([0-9a-f]{11})-[0-9a-f]{12}$")


def uploaded(store):
    """The day a file was uploaded, read from its storage ID, or None for older kinds of ID."""
    m = STORE.search(store or "")
    if not m:
        return None
    t = datetime.datetime.utcfromtimestamp(int(m.group(1), 16) / 1000)
    return t.isoformat()[:19] if datetime.datetime(2014, 1, 1) < t < datetime.datetime.utcnow() + datetime.timedelta(days=1) else None


def compare_versions(d, doi, vs):
    """Ask the site for the version the archive saw, and compare the two."""
    w = d.execute("SELECT ts,version,files FROM wb WHERE doi=? AND state='page'", (doi,)).fetchone()
    n = 0
    reg = d.execute("SELECT version,sizes,title,authors,formats,access FROM dc WHERE doi=?", (doi,)).fetchone()
    # Versions that are no longer public. Harvard's software says which were openly withdrawn, and why; those explain what went with them.
    asked = {}
    nver = (d.execute("SELECT version FROM nih WHERE doi=?", (doi,)).fetchone() or [None])[0]
    for ver in dict.fromkeys(skipped(vs) + [x for x in ((w or [0, 0])[1], (reg or [0])[0], nver) if numbers(x) and all(vnum(v) != x for v in vs)]):
        asked[ver] = version_state(doi, ver)
    withdrawn = {k: v for k, v in asked.items() if v and v["state"] == "withdrawn"}
    unclear = any(v is None or v["state"] == "public" for v in asked.values())      # public, yet not in the history: the site isn't whole yet
    for ver, v in withdrawn.items():
        if (v.get("last_updated") or "")[:10] >= OUTAGE:
            found(d, "version-withdrawn", doi, ver, 1, "A version has been openly withdrawn since the outage began", {"version": ver, "reason_given": v["reason"], "last_updated": v["last_updated"]})
    for ver, v in asked.items():
        if v and v["state"] == "missing" and (ver in skipped(vs) or ver == nver) and not (w and w[1] == ver) and not (reg and reg[0] == ver):
            found(d, "version-skipped", doi, ver, 2, "A version number is missing from the dataset's history, without a withdrawal record",
                  {"title": reg[2] if reg else None, "version": ver, "versions_now": [vnum(x) for x in vs][:20],
                   "check_first": "This shows that a version is gone, not when it went. It may have been years ago."})
    # A file with a DOI of its own was published at some point, so it has to be in some version
    if not withdrawn and not unclear:
        here = {f["pid"] for v in vs for f in vfiles(v)}
        lone = [x for x in d.execute("SELECT pid,name FROM dcf WHERE pid>? AND pid<?", (doi + "/", doi + "0")) if x[0] not in here]
        if lone:
            found(d, "file-gone", doi, "doi:" + lone[0][0], 2, "A file with its own DOI is in no version of the dataset",
                  {"title": reg[2] if reg else None, "files": [f"{n or ''} ({p})" for p, n in lone][:20], "compared_with": "the DOI registry"})
    if w:
        ev = {"archived_page": f"https://web.archive.org/web/{w[0]}/https://dataverse.harvard.edu/dataset.xhtml?persistentId=doi:{doi.upper()}"}
        same = next((v for v in vs if vnum(v) == w[1]), None)
        old = json.loads(w[2] or "[]")
        if same is None:
            if (asked.get(w[1]) or {}).get("state") == "missing":
                found(d, "version-gone", doi, w[1], 3, "A version seen in the archive is gone from the dataset's history, without a withdrawal record",
                      {"version": w[1], "versions_now": [vnum(v) for v in vs][:20]}, ev)
        else:
            fs = vfiles(same)
            for name, fid, fp in old:
                unf = fp.startswith("UNF")
                converted = False
                if name == WHOLE:
                    now = [same["UNF"]] if same.get("UNF") else []
                    # it covers whichever files are in converted form, so it moves when one is converted or converted back
                    was_tab = json.loads(reg[4]).count(TAB) if reg and reg[0] == w[1] and reg[4] else None
                    converted = was_tab is None or was_tab != sum(1 for f in fs if f["unf"])
                else:
                    hit = [f for f in fs if fid and fid in (f["id"], f["pid"])] or [f for f in fs if f["name"] == name]
                    if not hit and not any(stem(f["name"]) == stem(name) for f in fs):
                        found(d, "file-gone", doi, f"{w[1]}:{name}", 2, "A file in an archived version is missing from that same version now",
                              {"version": w[1], "file": name}, ev)
                    if not hit:
                        continue
                    now = [f["unf"] for f in hit if f["unf"]] if unf else [f["ck"] for f in hit if f["type"] == "MD5" and f["ck"]]
                now = [x for x in now if not unf or x.rsplit(":", 1)[0] == fp.rsplit(":", 1)[0]]       # same kind of fingerprint only
                if not now:
                    continue
                n += 1
                if fp not in now:
                    found(d, "same-version" if not converted else "same-version-unclear", doi, f"{w[1]}:{name}:{now[0]}", 3 if not converted else 1, "A data file differs from its archived fingerprint, in the same version",
                          {"version": w[1], "file": name, "fingerprint_before": fp, "fingerprint_now": now[0],
                           **({"check_first": "This kind of fingerprint can also change if Harvard re-converted the file. Compare the values."} if unf else {})}, ev)
    # NIH's list: every file it saw has to be in some version that was public by then
    old = d.execute("SELECT title,seen,files,version FROM nih WHERE doi=?", (doi,)).fetchone()
    if old:
        public = [v for v in vs if (v.get("releaseTime") or "9")[:10] <= (old[1] or "0")[:10]]
        by_then = [f for v in public for f in vfiles(v)]          # may be empty: that is what a dataset whose only file is gone looks like
        ids, names = {f["id"] for f in by_then} | {f["pid"] for f in by_then if f["pid"]}, {stem(f["name"]) for f in by_then}
        gone = [x for x, i in json.loads(old[2]) if (i not in ids if i.isdigit() or i.startswith("10.") else x and stem(x) not in names)]
        if gone and public and not withdrawn and not unclear:
            found(d, "file-gone", doi, "nih:" + ",".join(sorted(gone))[:80], 2, "Files listed before the outage are in no version from that time",
                  {"title": old[0], "files": gone[:20], "compared_with": f"NIH's copy of Harvard's catalog, {old[1]}"})
    # the DOI registry: the same version has to hold files of the same sizes
    old = reg
    same = old and next((v for v in vs if vnum(v) == old[0]), None)
    sizes = 0
    if old and not same and (asked.get(old[0]) or {}).get("state") == "missing" and max(numbers(vnum(v)) or (0, 0) for v in vs) < numbers(old[0]):
        found(d, "rolled-back", doi, old[0], 3, "The dataset's newest version is older than before the outage",
              {"title": old[2], "version_before": old[0], "version": max((vnum(v) for v in vs), key=numbers)})
    if same:
        # Harvard's software registers the size of every file the dataset holds: all versions, and also files waiting in an unpublished
        # draft. So a size only the registry has proves nothing alone, while a public file whose size was never registered stands out.
        ever = {f["id"]: f for v in vs if (numbers(vnum(v)) or (0, 0)) <= numbers(old[0]) for f in vfiles(v)}
        was, fs = json.loads(old[1]), vfiles(same)
        sizes = len(was)
        lost = minus(was, [f["size"] for f in ever.values()])
        new = minus([f["size"] for f in fs if f["size"]], was) if was else []
        # Turning a spreadsheet into Harvard's tab format, or back, changes its size and nothing else. So a new size is explained if the file
        # is in that format now, or if one that was in that format is among those that went.
        form = dict(zip(was, json.loads(old[4]))) if old[4] else {}
        spare = sum(1 for x in lost if form.get(x, TAB) == TAB)
        plainly = [f for f in fs if f["size"] in new and not f["size0"] and not f["unf"]]
        odd = plainly[spare:] if len(plainly) > spare else []
        det = {"title": old[2], "version": old[0], "sizes_before_only": lost[:20], "sizes_now_only": new[:20], "files": [f["name"] for f in (odd or fs) if f["size"] in new][:20],
               "check_first": "Confirm with a fingerprint or an archived copy."}
        if odd:
            found(d, "size", doi, f"{old[0]}:{','.join(new)}"[:120], 3 if lost else 2, "A public file's size was never registered for this version", det)
        elif new:
            found(d, "size-converted", doi, f"{old[0]}:{','.join(new)}"[:120], 1, "A file's size changed, which a format conversion would explain", det)
        elif lost:
            found(d, "size-unmatched", doi, f"{old[0]}:{','.join(lost)}"[:120], 1, "The DOI registry has a file size that no public version has", det)
        shut = [f["name"] for f in fs if f["locked"]]
        if old[5] == "open" and shut:
            found(d, "locked", doi, old[0], 2, "Data recorded as open is now locked, with no new version",
                  {"title": old[2], "version": old[0], "files": shut[:20], "last_updated": same.get("lastUpdateTime"),
                   "check_first": "Harvard may have locked it for a reason such as privacy. Look for a note on the page."})
        for f in fs:                                  # files with a registry record of their own can be compared one to one
            one = f["pid"] and d.execute("SELECT size,format FROM dcf WHERE pid=?", (f["pid"],)).fetchone()
            if one and f["size"] and one[0] not in (f["size"], f["size0"]) and one[1] != TAB and not f["unf"]:
                found(d, "size", doi, f"file:{f['pid']}:{f['size']}", 3, "A file's size differs from its own DOI record",
                      {"title": old[2], "version": old[0], "file": f["name"], "sizes_before_only": [one[0]], "sizes_now_only": [f["size"]]})
        edited = (same.get("lastUpdateTime") or "")[:10] >= OUTAGE
        cit = {f.get("typeName"): f.get("value") for f in (((same.get("metadataBlocks") or {}).get("citation") or {}).get("fields") or [])}
        if isinstance(cit.get("title"), str) and plain(cit["title"])[:250] != plain(old[2])[:250]:
            found(d, "title", doi, old[0], 2, "The title changed with no new version" + ("" if edited else ", and no edit is recorded"), {"version": old[0], "last_updated": same.get("lastUpdateTime"), "title_before": old[2], "title_now": cit["title"]})
        # by the words in the names, because the two records can order "Last, First" differently
        words = lambda t: set(re.findall(r"\w+", fold(t)))
        people = [(a.get("authorName") or {}).get("value") or "" for a in cit.get("author") or [] if isinstance(a, dict)]
        there = set().union(*map(words, people)) if people else set()
        dropped = [a for a in json.loads(old[3] or "[]") if words(a) - there]
        if people and dropped:
            found(d, "authors", doi, old[0], 2, "The author list changed with no new version" + ("" if edited else ", and no edit is recorded"),
                  {"title": old[2], "last_updated": same.get("lastUpdateTime"), "version": old[0], "authors_before": "; ".join(json.loads(old[3])), "authors_now": "; ".join(people)})
    # Administrators can edit a published version without making a new one. The only trace is a "last updated" time later than the release.
    for v in vs:
        rel, upd = v.get("releaseTime") or "", v.get("lastUpdateTime") or ""
        if rel and upd[:10] >= OUTAGE and upd[:19] > (datetime.datetime.fromisoformat(rel[:19].rstrip("Z")) + datetime.timedelta(hours=1)).isoformat():
            found(d, "edited", doi, f"{vnum(v)}:{upd}", 2, "A published version was edited after release, with no new version",
                  {"version": vnum(v), "released": rel, "last_updated": upd, "title": old[2] if old else None,
                   "check_first": "The record says when, not what. Compare the page with its archived copy. Fixing a typo is a normal use of this."},
                  {"archived_page": f"https://web.archive.org/web/{w[0]}/https://dataverse.harvard.edu/dataset.xhtml?persistentId=doi:{doi.upper()}"} if w else None)
    # a file uploaded after its version was released can't have been in that version
    first = {}
    for v in sorted(vs, key=lambda v: v.get("releaseTime") or "9"):
        for f in vfiles(v):
            first.setdefault((f["id"], f["store"]), (vnum(v), v.get("releaseTime"), v.get("createTime"), f))
    for ver, rel, made, f in first.values():
        up = uploaded(f["store"]) or (f["made"] + "T00:00:00" if len(f["made"]) == 10 else None)
        after = lambda t: up > (datetime.datetime.fromisoformat(t[:19].rstrip("Z")) + datetime.timedelta(days=1)).isoformat()
        # a dataset brought in from elsewhere keeps its old release date, but its version record is as new as its files
        if up and rel and up[:10] >= OUTAGE and after(rel) and after(made or rel):
            found(d, "late-upload", doi, f"{ver}:{f['id']}", 3, "A file was uploaded after the version it belongs to was released",
                  {"version": ver, "released": rel, "uploaded": up, "file": f["name"]})
    d.execute("INSERT OR REPLACE INTO cmp VALUES(?,?,?)", (doi, n, sizes))
    if not unclear:
        second_look(d, doi)
    return not unclear


def check_missing(d, b):
    """Datasets in the frozen copies that the site no longer lists."""
    s = kget(d, "sweep:dataset") or {}
    if not s.get("done") or s.get("partial"):
        return
    n = s["n"]
    # Two groups, each held on its own if too many are unlisted. First the datasets shown to be public shortly before the outage. Then
    # those only the DOI registry knows: it drops the version number when a dataset is withdrawn, so these should be public as well,
    # but a withdrawal that was never passed on would still be among them.
    sure = "SELECT doi,title FROM nih UNION ALL SELECT doi,title FROM dc WHERE created>=:recent UNION ALL SELECT doi,title FROM live WHERE sweep>0"
    ctl_sql = "SELECT doi FROM live WHERE sweep=? AND state='ok' ORDER BY RANDOM() LIMIT 3"
    known, counts = [], {}
    for group, src in (("", sure), ("-registry-only", f"SELECT doi,title FROM dc WHERE doi NOT IN (SELECT doi FROM ({sure}))")):
        arg = {"recent": RECENT, "n": n}
        rows = d.execute(f"""SELECT k.doi, MAX(k.title), l.strikes, l.last_strike, l.state FROM ({src}) k
            LEFT JOIN live l ON l.doi=k.doi WHERE l.doi IS NULL OR l.sweep<:n GROUP BY k.doi""", arg).fetchall()
        base = d.execute(f"SELECT COUNT(DISTINCT doi) FROM ({src})", arg).fetchone()[0]
        held = len(rows) > max(HOLD_MIN, base * HOLD_SHARE)
        counts[group.strip("-") or "in_nih_copy_or_new"] = {"known": base, "unlisted": len(rows), "held": held}
        if held:
            log(f"harvard: {len(rows)} of {base} known datasets{group.replace('-', ' ')} aren't listed; too many at once, so held, not counted")
        else:
            known += [(*x, group) for x in rows]
    kset(d, "unlisted", {"on": now_iso()[:10], **counts})
    # "not found" means something only if the site finds a dataset we know is there
    ctl = d.execute(ctl_sql, (n,)).fetchall() if known else []
    if known and not all(isinstance(versions(x[0]), list) for x in ctl or [("none",)]):
        log("harvard: the site isn't finding datasets it lists, so nothing was counted as missing")
        return
    for doi, title, strikes, last, state, group in known:
        if not b.left(20):
            break
        if state == "gone" or (last and age(last) < CONFIRM_DAYS):
            continue
        vs = versions(doi)
        if vs is None:
            if answer["status"] in REFUSED:
                break
            continue
        now = now_iso()
        if isinstance(vs, list):                 # there, only not listed
            d.execute("INSERT OR IGNORE INTO live(doi,title,first_seen) VALUES(?,?,?)", (doi, title, now))
            d.execute("UPDATE live SET sweep=?,state='unlisted',strikes=0,last_strike=NULL WHERE doi=?", (n, doi))
            continue
        k = (strikes or 0) + 1
        d.execute("INSERT OR IGNORE INTO live(doi,title,first_seen,sweep) VALUES(?,?,?,0)", (doi, title, now))
        d.execute("UPDATE live SET strikes=?,last_strike=?,state=? WHERE doi=?", (k, now, "gone" if k >= 2 else "missing-once", doi))
        if k >= 2 and vs == "withdrawn":
            # the registry drops a dataset's version when it is withdrawn, so if our copy of it lacks the dataset, this is old news
            before = kget(d, "frozen:dc") and not d.execute("SELECT 1 FROM dc WHERE doi=?", (doi,)).fetchone()
            how = version_state(doi, ":latest-published") or {}
            found(d, "withdrawn-earlier" if before else "withdrawn" + group, doi, "withdrawn", 1 if before else 2, "A dataset public before the outage has been withdrawn",
                  {"title": title, "first_missing": last, "reason_given": how.get("reason"), "last_updated": how.get("last_updated"), "check_first": "Open the DOI and read Harvard's notice. It may give a reason, and a date before the outage."})
        elif k >= 2:
            found(d, "gone" + group, doi, "gone", 3, "A dataset known before the outage is gone, without even a withdrawal record",
                  {"title": title, "first_missing": last, "compared_with": "the DOI registry only" if group else "copies made shortly before the outage",
                   "check_first": "Open the DOI. If Harvard shows a notice page, it was done openly."})
        d.commit()
        nap(0.5)
    d.commit()


def compare_lists(d):
    """Use the full file list to pick out datasets worth a look now. The version history then decides, so nothing here is a finding."""
    f = kget(d, "sweep:file") or {}
    if not f.get("done") or f.get("partial") or kget(d, "compared") == f["n"]:
        return
    top = 0
    for (files,) in d.execute("SELECT files FROM nih"):
        top = max([top] + [int(i) for _, i in json.loads(files) if i.isdigit()])
    pick, checked = [], 0
    for doi, files, ver, sizes, dcver in d.execute("""SELECT l.doi,n.files,l.version,c.sizes,c.version FROM live l
            LEFT JOIN nih n ON n.doi=l.doi LEFT JOIN dc c ON c.doi=l.doi WHERE l.state='ok'""").fetchall():
        rows = d.execute("SELECT fid,name,size FROM lf WHERE doi=? AND sweep=?", (doi, f["n"])).fetchall()
        if ver != dcver:
            continue                             # a newer version explains a difference
        if not rows:
            if len(files or "[]") > 2:           # it had files and now lists none
                pick.append((doi,))
            continue
        checked += 1
        ids, names = {str(r[0]) for r in rows}, {stem(r[1]) for r in rows}
        if (any((i not in ids if i.isdigit() else x and stem(x) not in names) for x, i in json.loads(files or "[]"))
                or (json.loads(sizes or "[]") and minus([r[2] for r in rows if r[2]], json.loads(sizes)))
                or (files and top and max(r[0] for r in rows) > top)):
            pick.append((doi,))
    d.executemany("INSERT OR IGNORE INTO suspect VALUES(?)", pick)
    kset(d, "lists", {"on": now_iso()[:10], "compared": checked, "looked_at_closely": len(pick)})
    kset(d, "compared", f["n"])
    d.commit()
    log(f"harvard: file lists compared for {checked} datasets, {len(pick)} to look at closely")


def one_by_one(d, b):
    """Full version histories. First whatever the lists made suspicious, then archived pages, then the rest, most cited first."""
    everyone(d)
    if not d.execute("SELECT 1 FROM wb WHERE compared IS NULL LIMIT 1").fetchone():        # all read once: go round again, a month later
        d.execute("UPDATE wb SET compared=NULL WHERE compared<?", ((datetime.datetime.utcnow() - datetime.timedelta(days=30)).isoformat(),))
        d.commit()
    rows = [r[0] for r in d.execute("SELECT DISTINCT doi, day FROM found WHERE sure=0") if age(r[1]) >= AGAIN_DAYS]
    rows += [r[0] for r in d.execute("SELECT doi FROM suspect")]
    rows += [r[0] for r in d.execute("""SELECT l.doi FROM live l WHERE l.updated>=? AND l.state='ok' AND (l.looked IS NULL OR l.looked<l.updated)""", (OUTAGE,))]
    rows += [r[0] for r in d.execute("""SELECT doi FROM wb WHERE compared IS NULL
        ORDER BY (state='page' AND files!='[]') DESC, cites DESC LIMIT 30000""")]
    seen = fails = 0
    for doi in dict.fromkeys(rows):
        if not b.left(20):
            break
        vs = versions(doi)
        if vs is None:
            fails += 1
            if fails >= (2 if answer["status"] in REFUSED else 5):
                log(f"harvard: version histories stopped answering ({answer['status']}); the rest waits for the next run")
                kset(d, "stopped", {"on": now_iso(), "status": answer["status"]})
                break
            nap(180 if answer["status"] in REFUSED and b.left(240) else 5)
            continue
        fails = 0
        now = now_iso()
        if isinstance(vs, list):
            clear = True
            seen_now.clear()
            try:
                clear = compare_versions(d, doi, vs)
            except Exception as e:                   # one odd record must not stop the rest
                d.rollback()
                log(f"harvard: {doi} could not be compared: {type(e).__name__}: {e}")
            seen += 1
            if not clear:                            # the site didn't say what became of a version, so come back to this one
                d.commit()
                nap(2)
                continue
            d.execute("UPDATE live SET looked=? WHERE doi=?", (now, doi))
            d.execute("UPDATE wb SET compared=? WHERE doi=?", (now, doi))   # a missing one is tried again when it's back
        d.execute("DELETE FROM suspect WHERE doi=?", (doi,))
        d.commit()
        nap(2)                                   # one dataset every few seconds: another repository cut off a faster test
    log(f"harvard: {seen} version histories read")


def rolled_back(d):
    """Datasets the list shows with an older version than before the outage, as a restore from an old backup would leave them.
    The site's list can lag behind the site itself, so these are only put first in line; the version history decides."""
    rows = d.execute("SELECT l.doi,l.version,c.version FROM live l JOIN dc c ON c.doi=l.doi WHERE l.state='ok'").fetchall()
    back = [(x,) for x, now, was in rows if numbers(now) and numbers(was) and numbers(now) < numbers(was)]
    if (kget(d, "versions") or {}).get("pass") != (kget(d, "sweep:dataset") or {}).get("n"):
        d.executemany("INSERT OR IGNORE INTO suspect VALUES(?)", back)
    kset(d, "versions", {"on": now_iso()[:10], "pass": (kget(d, "sweep:dataset") or {}).get("n"), "compared": len(rows), "listed_with_an_older_version": len(back)})
    d.commit()
    log(f"harvard: versions compared for {len(rows)} datasets, {len(back)} listed with an older one than before")


def hand_over(c, d):
    """Pass findings to the review list, unless one kind turns up in so many datasets that something general must be behind it."""
    held = {}
    done = d.execute("SELECT COUNT(*) FROM cmp").fetchone()[0]
    base = max(done, d.execute("SELECT COUNT(*) FROM live WHERE state='ok'").fetchone()[0] if (kget(d, "sweep:file") or {}).get("done") else 0)
    for kind, n in d.execute("SELECT kind,COUNT(DISTINCT doi) FROM found WHERE sure=1 GROUP BY kind").fetchall():
        per = base if kind.startswith(("same-file", "gone", "withdrawn", "rolled-back", "registry")) else done
        if n > min(KIND_MAX, max(HOLD_MIN, per * KIND_SHARE)):
            held[kind] = n
            continue
        for doi, key, sev, summ, det, ev in d.execute("SELECT doi,key,severity,summary,detail,evidence FROM found WHERE sent=0 AND sure=1 AND kind=?", (kind,)).fetchall():
            pagewatch.log_change(c, doi, "data", sev, summ, json.loads(det), json.loads(ev), f"hw-{kind}:{key}"[:180])
            d.execute("UPDATE found SET sent=1 WHERE kind=? AND doi=? AND key=?", (kind, doi, key))
    kset(d, "held:kinds", held)
    c.commit()
    d.commit()
    if held:
        log(f"harvard: held as too many at once: {held}")


def write_site(c, d, up):
    q = lambda s: d.execute(s).fetchone()[0]
    files = q("SELECT COALESCE(SUM(json_array_length(files)),0) FROM wb WHERE state='page'")
    out = {"updated": now_iso(), "site_answering": up,
           "read_me": "Leads are unreviewed differences between records, most with ordinary causes. They are not findings, and none is a claim about any person.",
           "before": {"nih_catalog": kget(d, "frozen:nih"), "doi_registry": kget(d, "frozen:dc"), "doi_registry_single_files": kget(d, "frozen:dcf"), "doi_registry_size": kget(d, "dc_expected"),
                      "progress": {"nih": q("SELECT COUNT(*) FROM nih"), "doi_registry": q("SELECT COUNT(*) FROM dc")},
                      "archive": {"datasets_checked": q("SELECT COUNT(*) FROM wb WHERE checked IS NOT NULL"),
                                  "pages_kept": q("SELECT COUNT(*) FROM wb WHERE state='page'"),
                                  "with_fingerprints": q("SELECT COUNT(*) FROM wb WHERE state='page' AND files!='[]'"), "file_fingerprints": files}},
           "after": {"datasets_listed": q("SELECT COUNT(*) FROM live WHERE state='ok'"), "files_listed": q("SELECT COUNT(*) FROM lf"),
                     "dataset_pass": kget(d, "sweep:dataset"), "file_pass": kget(d, "sweep:file"),
                     "archived_fingerprints_compared": q("SELECT COALESCE(SUM(prints),0) FROM cmp"),
                     "file_sizes_compared": q("SELECT COALESCE(SUM(sizes),0) FROM cmp"), "version_histories_read": q("SELECT COUNT(*) FROM cmp"),
                     "file_lists": kget(d, "lists"), "versions": kget(d, "versions"), "doi_record_edits": kget(d, "registry_edits"),
                     "last_refusal": kget(d, "stopped"), "missing_once": q("SELECT COUNT(*) FROM live WHERE state='missing-once'"), "not_listed": kget(d, "unlisted"),
                     "waiting_for_a_second_look": q("SELECT COUNT(DISTINCT doi) FROM found WHERE sure=0 AND severity>=2"),
                     "cleared_by_a_second_look": kget(d, "cleared") or 0, "held": kget(d, "held:kinds") or {}},
           "approved": [{"doi": a, "detected": t[:10], "summary": s} for a, t, s in c.execute(
               "SELECT doi,detected,summary FROM changes WHERE status='approved' ORDER BY detected DESC")],
           "leads_for_review": dict(c.execute("""SELECT substr(k,4,instr(k,':')-4), COUNT(DISTINCT doi) FROM
               (SELECT doi, json_extract(detail,'$.key') k FROM changes WHERE status IN ('new','in review') AND severity>=2) GROUP BY 1""").fetchall())}
    os.makedirs(SITE, exist_ok=True)
    with open(os.path.join(SITE, "harvard.json"), "w") as f:
        json.dump(out, f, indent=1)


def run(minutes):
    c, d = common.db(), conn()
    end = time.time() + 60 * minutes
    left = lambda: max(0.5, (end - time.time()) / 60)
    up = "down"

    def step(name, fn, share):
        try:
            fn(Budget(left() * share))
        except Exception as e:
            log(f"harvard: {name} stopped: {type(e).__name__}: {e}")
            d.rollback()
        d.commit()

    step("NIH copy", lambda b: save_nih(d, b), 0.5)
    step("DOI registry", lambda b: save_dc(d, b), 0.6)
    step("DOI edits", lambda b: registry_edits(d, b), 0.2)
    if kget(d, "frozen:nih") and kget(d, "frozen:dc"):
        open(os.path.join(common.STATE_DIR, "FROZEN"), "w").close()      # the workflow then keeps a permanent copy
    Budget(2)
    up = is_up()
    log(f"harvard: is the site answering? {up}")
    if up == "yes":
        step("dataset list", lambda b: sweep(d, b, "dataset"), 0.3)
        step("versions", lambda b: rolled_back(d) if (kget(d, "sweep:dataset") or {}).get("done") else None, 0.5)
        step("missing datasets", lambda b: check_missing(d, b), 0.15)
        # the archived pages come before the file list: they are the strongest test, and the list takes many hours
        step("histories", lambda b: one_by_one(d, b), 0.45)
        step("file list", lambda b: sweep(d, b, "file"), 0.7)
        step("file lists", lambda b: compare_lists(d), 0.5)
    step("archive", lambda b: save_wayback(d, b), 0.95)
    Budget(15)
    try:
        hand_over(c, d)
        import autoreview
        autoreview.run(c, "harvard")
    except Exception as e:
        log(f"harvard: review step failed: {type(e).__name__}: {e}")
    write_site(c, d, up)
    c.commit()
    d.commit()
    d.close()


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 60)
