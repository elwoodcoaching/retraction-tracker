"""Shadow watch: every journal-article and conference-paper record in Crossref, every field.

Publishers re-file metadata with Crossref every day (about 100,000 journal
articles a day). For each re-filed record we keep a small fingerprint (hashes
of the title, abstract, author list, landing-page host and license, plus
counts), and compare the new record with the last one we saw. A change counts
as a candidate when no correction, retraction or other notice was linked to the
paper in the meantime.

Runs in its own GitHub Actions job with its own database ("shadow"), so it
never slows the main tracker. Each run:
  1. walks forward through the days since the last run (the live watch);
  2. spends the rest of its time walking backward through older days, to build a
     baseline for every record (no detections from that pass: Crossref only
     serves a record's latest version). A paper is watched from the day it has a
     baseline; all 126 million take roughly five to six weeks of nightly runs;
  3. opens review issues for the most serious candidates (private repo);
  4. writes data/integrity/shadow.json: counts only, plus changes a person
     has approved. Unreviewed candidates never go public.

Fingerprints are spread over eight database files so each stays well under
GitHub's 2 GB limit for a release file.
"""
import datetime
import html
import json
import os
import re
import sqlite3
import sys
import urllib.parse

from common import Budget, crossref, h64, log, norm_doi, now_iso, openalex

STATE = os.environ.get("SHADOW_STATE", "shadow")
SITE = os.environ.get("TRACKER_SITE_DATA", "data/integrity")
SHARDS = 8  # SQLite attaches at most 10 files
BACKFILL_UNTIL = os.environ.get("SHADOW_BACKFILL_UNTIL", "2012-01-01")
WINDOWS = (("00:00:00", "05:59:59"), ("06:00:00", "11:59:59"), ("12:00:00", "17:59:59"), ("18:00:00", "23:59:59"))
BULK = 40  # this many of one kind of change at one publisher in one day = a platform-wide re-filing, not a quiet edit
SELECT = "DOI,title,abstract,author,references-count,updated-by,deposited,created,resource,license,publisher,container-title"
GRACE = 60  # days to wait for a separate notice before a marked paper is sent for review
BARE = re.compile(r"^[\W_]*(withdrawn|retracted|removed)[\W_]*(abstract)?[\W_\d]*$", re.I)  # pulled meeting abstracts
MARK = re.compile(r"^[\W_]*(retracted|retraction|withdrawn|removed|temporary removal|expression of concern)\b", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS cand(
  id INTEGER PRIMARY KEY, doi TEXT, day TEXT, detected TEXT, sev INTEGER, kinds TEXT,
  detail TEXT, publisher TEXT, journal TEXT, status TEXT, issue INTEGER, UNIQUE(doi, day));
CREATE TABLE IF NOT EXISTS marks(
  doi TEXT PRIMARY KEY, first_seen TEXT, publisher TEXT, journal TEXT, title TEXT, checked TEXT, notice INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS stats(day TEXT PRIMARY KEY, records INTEGER, first_seen INTEGER,
  compared INTEGER, changed INTEGER, announced INTEGER, bulk INTEGER, kinds TEXT);
"""
FP = """CREATE TABLE IF NOT EXISTS {s}.fp(
  dh INTEGER PRIMARY KEY, dep INTEGER, ft INTEGER, fa INTEGER, fau INTEGER,
  na INTEGER, nr INTEGER, host INTEGER, lic INTEGER, mark INTEGER, upd INTEGER)"""


def h32(s):
    """A 32-bit hash: enough to compare two versions of one record, and half the storage."""
    return h64(s) & 0xFFFFFFFF


def db():
    os.makedirs(STATE, exist_ok=True)
    c = sqlite3.connect(os.path.join(STATE, "shadow.sqlite"), timeout=60)
    c.executescript(SCHEMA)
    c.execute("PRAGMA synchronous=OFF")
    for i in range(SHARDS):
        c.execute(f"ATTACH DATABASE ? AS f{i}", (os.path.join(STATE, f"fp{i}.sqlite"),))
        c.execute(f"PRAGMA f{i}.synchronous=OFF")
        c.execute(f"PRAGMA f{i}.cache_size=-200000")
        c.execute(FP.format(s=f"f{i}"))
    return c


def kv_get(c, k, d=None):
    r = c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else d


def kv_set(c, k, v):
    c.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, json.dumps(v)))


def clean(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def loose(s):
    return re.sub(r"[^a-z0-9]+", "", clean(s).lower())


def epoch(iso):
    try:
        return int(datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
    except Exception:
        return 0


def fingerprint(it):
    title = clean(" ".join(it.get("title") or []))
    authors = [f"{loose(a.get('family') or a.get('name') or '')},{loose(a.get('given') or '')[:1]}"
               for a in it.get("author") or []]
    url = (((it.get("resource") or {}).get("primary") or {}).get("URL") or "")
    host = urllib.parse.urlsplit(url).netloc.lower().removeprefix("www.")
    lic = sorted((l.get("URL") or "").lower().rstrip("/") for l in it.get("license") or [])
    abstract = clean(it.get("abstract"))
    return dict(
        doi=norm_doi(it["DOI"]), dep=epoch((it.get("deposited") or {}).get("date-time") or ""),
        ft=h32(loose(title)), fa=h32(loose(abstract)) if abstract else 0, fau=h32("|".join(authors)),
        na=len(authors), nr=it.get("references-count") or 0, host=h32(host) if host else 0,
        lic=h32("|".join(lic)) if lic else 0, mark=1 if MARK.match(title) else 0,
        # Only separate notices count. A paper listed as its own notice (Elsevier's usual practice) has announced nothing.
        upd=sum(norm_doi(u.get("DOI")) != norm_doi(it["DOI"]) for u in it.get("updated-by") or []),
        _title=title, _authors=[clean(f"{a.get('given') or ''} {a.get('family') or a.get('name') or ''}")
                                for a in (it.get("author") or [])[:25]],
        _abstract=abstract[:1500], _host=host, _lic=lic,
        _publisher=(it.get("publisher") or "")[:120], _journal=((it.get("container-title") or [""])[0])[:200],
        _new=((it.get("created") or {}).get("date-time") or "")[:10] == ((it.get("deposited") or {}).get("date-time") or "")[:10],
    )


COLS = ("dep", "ft", "fa", "fau", "na", "nr", "host", "lic", "mark", "upd")


def shard(dh):
    return f"f{dh % SHARDS}"


def compare(old, fp):
    """Return (severity, kinds, detail) for what changed between two versions of a record."""
    o = dict(zip(COLS, old))
    if o["dep"] and fp["dep"] and fp["dep"] <= o["dep"]:
        return 0, [], {}
    kinds, sev, detail = [], 0, {}
    if fp["mark"] and not o["mark"]:
        kinds.append("title now marked retracted or withdrawn"); sev = max(sev, 3)
        detail["title_after"] = fp["_title"]
    elif fp["ft"] != o["ft"]:
        kinds.append("title"); sev = max(sev, 3); detail["title_after"] = fp["_title"]
    if fp["fau"] != o["fau"]:
        if fp["na"] != o["na"]:
            kinds.append("authors added or removed"); sev = max(sev, 3)
            detail["authors_before_count"], detail["authors_after_count"] = o["na"], fp["na"]
        else:
            kinds.append("author names or order"); sev = max(sev, 2)
        detail["authors_after"] = fp["_authors"]
    if o["fa"] and fp["fa"] and fp["fa"] != o["fa"]:
        kinds.append("abstract"); sev = max(sev, 2); detail["abstract_after"] = fp["_abstract"]
    if o["fa"] and not fp["fa"]:
        kinds.append("abstract removed"); sev = max(sev, 2)
    if o["nr"] and fp["nr"] != o["nr"]:
        kinds.append("reference count"); sev = max(sev, 1)
        detail["references_before"], detail["references_after"] = o["nr"], fp["nr"]
    if o["host"] and fp["host"] != o["host"]:
        kinds.append("landing page moved"); sev = max(sev, 1); detail["landing_host_after"] = fp["_host"]
    if o["lic"] and fp["lic"] != o["lic"]:
        kinds.append("license"); sev = max(sev, 1); detail["license_after"] = fp["_lic"]
    return sev, kinds, detail


def save(c, fp, replace=True):
    dh = h64(fp["doi"])
    verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
    c.execute(f"{verb} INTO {shard(dh)}.fp(dh,{','.join(COLS)}) VALUES(?,{','.join('?' * len(COLS))})",
              [dh] + [fp[k] for k in COLS])


def walk_day(c, b, day, live):
    """Process every journal-article record filed with Crossref on `day`, in four six-hour windows.
    Resumable: a saved cursor may have expired by the next run, in which case the window starts over.
    Records already handled are recognised by their filing time and skipped, so nothing counts twice."""
    pos = kv_get(c, f"pos_{day}", [0, "*"])
    st = kv_get(c, f"st_{day}", {"records": 0, "first_seen": 0, "compared": 0, "changed": 0,
                                 "announced": 0, "kinds": {}, "rows": []})
    w, cur = pos
    resumed = cur != "*"
    while w < len(WINDOWS):
        if not b.left():
            return False
        lo, hi = WINDOWS[w]
        d = crossref("works", filter=f"from-deposit-date:{day}T{lo},until-deposit-date:{day}T{hi},type:journal-article,type:proceedings-article",
                     rows="1000", cursor=cur, select=SELECT)
        if not d:
            if resumed and b.left():
                log(f"shadow: saved position on {day} no longer valid; restarting that window")
                cur, resumed = "*", False
                continue
            if b.left():
                log(f"shadow: request failed on {day}; resuming next run")
            return False
        resumed = False
        items = d["message"].get("items", [])
        for it in items:
            if norm_doi(it.get("DOI")):
                handle(c, st, fingerprint(it), live)
        cur = d["message"].get("next-cursor") if len(items) == 1000 else None
        if not cur:
            w, cur = w + 1, "*"
        kv_set(c, f"pos_{day}", [w, cur])
        kv_set(c, f"st_{day}", st)
        c.commit()
    if live:
        finish_day(c, day, st)
    c.execute("DELETE FROM kv WHERE k IN (?,?)", (f"pos_{day}", f"st_{day}"))
    c.commit()
    return True


def handle(c, st, fp, live):
    if not live:
        save(c, fp, replace=False)  # baseline pass: never overwrite a newer fingerprint
        return
    dh = h64(fp["doi"])
    old = c.execute(f"SELECT {','.join(COLS)} FROM {shard(dh)}.fp WHERE dh=?", (dh,)).fetchone()
    if old and fp["dep"] <= (old[0] or 0):
        return  # this filing was handled already
    st["records"] += 1
    save(c, fp)
    if not old:
        st["first_seen"] += 1
        return
    st["compared"] += 1
    sev, kinds, detail = compare(old, fp)
    if not kinds:
        return
    newly_marked = fp["mark"] and not old[COLS.index("mark")] and not fp["upd"]
    if newly_marked and BARE.match(fp["_title"]):
        k = "meeting abstract withdrawn (routine)"
        st["changed"] += 1
        st["kinds"][k] = st["kinds"].get(k, 0) + 1
        return
    if newly_marked:
        # Marked on its own record with no separate notice. Usually one follows within weeks, so it is logged now
        # and sent for review only if there is still nothing after GRACE days (see overdue()).
        c.execute("INSERT OR IGNORE INTO marks(doi,first_seen,publisher,journal,title) VALUES(?,?,?,?,?)",
                  (fp["doi"], now_iso()[:10], fp["_publisher"], fp["_journal"], fp["_title"][:400]))
        st["changed"] += 1
        k = "marked on its own record only"
        st["kinds"][k] = st["kinds"].get(k, 0) + 1
        return
    before = old[COLS.index("upd")] or 0
    # A new notice explains the change; so does any notice when the only news is a RETRACTED label.
    announced = fp["upd"] > before or (fp["upd"] > 0 and fp["mark"])
    st["changed"] += 1
    st["announced"] += announced
    for k in kinds:
        st["kinds"][k] = st["kinds"].get(k, 0) + 1
    if sev >= 2 and not announced:
        if fp["upd"]:
            detail["earlier_notices"] = fp["upd"]
        st["rows"].append([fp["doi"], sev, kinds, detail, fp["_publisher"], fp["_journal"]])


def overdue(c, limit=300):
    """Papers marked GRACE days ago: is there a separate notice yet? If not, that is a retraction nobody announced."""
    cut = (datetime.date.today() - datetime.timedelta(days=GRACE)).isoformat()
    for doi, first, pub, jr, title in c.execute("""SELECT doi, first_seen, publisher, journal, title FROM marks
            WHERE checked IS NULL AND first_seen<=? ORDER BY first_seen LIMIT ?""", (cut, limit)).fetchall():
        d = crossref("works/" + urllib.parse.quote(doi, safe="/"))
        if not d:
            continue
        fp = fingerprint(d["message"])
        c.execute("UPDATE marks SET checked=?, notice=? WHERE doi=?", (now_iso()[:10], int(fp["upd"] > 0), doi))
        if not fp["upd"] and fp["mark"]:
            c.execute("""INSERT OR IGNORE INTO cand(doi,day,detected,sev,kinds,detail,publisher,journal,status)
                         VALUES(?,?,?,?,?,?,?,?,'new')""",
                      (doi, first, now_iso(), 3, json.dumps([f"retracted or withdrawn with no separate notice after {GRACE} days"]),
                       json.dumps({"title_after": title, "marked_on": first}), pub, jr))
    c.commit()


def finish_day(c, day, st):
    """File the day's candidates. Many identical changes at one publisher on one day are a platform re-filing,
    kept in the counts but not sent for review."""
    groups = {}
    for doi, sev, kinds, detail, pub, jr in st["rows"]:
        for k in kinds:
            groups[(pub, k)] = groups.get((pub, k), 0) + 1
    bulk = 0
    for doi, sev, kinds, detail, pub, jr in st["rows"]:
        if all(groups[(pub, k)] >= BULK for k in kinds):
            bulk += 1
            continue
        c.execute("""INSERT OR IGNORE INTO cand(doi,day,detected,sev,kinds,detail,publisher,journal,status)
                     VALUES(?,?,?,?,?,?,?,?,'new')""", (doi, day, now_iso(), sev, json.dumps(kinds),
                                                       json.dumps(detail), pub, jr))
    c.execute("INSERT OR REPLACE INTO stats VALUES(?,?,?,?,?,?,?,?)",
              (day, st["records"], st["first_seen"], st["compared"], st["changed"], st["announced"], bulk,
               json.dumps(st["kinds"])))
    log(f"shadow: {day}: {st['records']} records, {st['compared']} compared, {st['changed']} changed "
        f"({st['announced']} with a notice, {bulk} in bulk re-filings)")


def live(c, b):
    yday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    day = kv_get(c, "live_day", yday)
    if not kv_get(c, "live_start"):
        kv_set(c, "live_start", day)
    while b.left() and day <= yday:
        if not walk_day(c, b, day, live=True):
            return
        day = (datetime.date.fromisoformat(day) + datetime.timedelta(days=1)).isoformat()
        kv_set(c, "live_day", day)
        c.commit()


def backfill(c, b):
    start = datetime.date.fromisoformat(kv_get(c, "live_start"))
    day = kv_get(c, "back_day", (start - datetime.timedelta(days=1)).isoformat())
    while b.left() and day >= BACKFILL_UNTIL:
        if not walk_day(c, b, day, live=False):
            break
        day = (datetime.date.fromisoformat(day) - datetime.timedelta(days=1)).isoformat()
        kv_set(c, "back_day", day)
        c.commit()
    log("shadow: baseline complete" if day < BACKFILL_UNTIL else f"shadow: baseline reaches back to {day}")


def enrich(c, rows):
    """Add title, field and OpenAlex's (often older) copy of the title and authors to candidates going to review."""
    if not rows:
        return {}
    out = {}
    for i in range(0, len(rows), 50):
        chunk = [r for r in rows[i:i + 50] if re.match(r"^10\.\d{4,9}/\S+$", r)]
        if not chunk:
            continue
        d = openalex("works", filter="doi:" + "|".join(chunk), **{"per-page": "50"},
                     select="doi,title,authorships,primary_topic,cited_by_count")
        for w in (d or {}).get("results", []):
            pt = w.get("primary_topic") or {}
            out[norm_doi(w.get("doi"))] = {
                "openalex_title": w.get("title"), "cites": w.get("cited_by_count") or 0,
                "openalex_authors": [a["author"]["display_name"] for a in (w.get("authorships") or [])[:25]],
                "field": (pt.get("field") or {}).get("display_name"), "domain": (pt.get("domain") or {}).get("display_name")}
    return out


NEG = re.compile(r"\b(not|no|never|without|non|lack|fail\w*|un\w+|in(effective|significant)\w*)\b", re.I)


def surnames(names):
    """Last names only, without accents or initials, so 'J. P. M\u00fcller' and 'Jan Muller' match."""
    import unicodedata
    out = []
    for n in names or []:
        t = "".join(ch for ch in unicodedata.normalize("NFKD", str(n)) if not unicodedata.combining(ch)).lower()
        w = [x for x in re.findall(r"[^\W\d_]+", t) if len(x) > 1 and x not in ("jr", "sr", "ii", "iii", "md", "phd")]
        out.append(w[-1] if w else t.strip())
    return out


def routine(kinds, detail, x, crowd):
    """Why a flag is ordinary housekeeping, or None if a person should see it. x is OpenAlex's older copy of the record."""
    import difflib
    if any("retracted or withdrawn" in k for k in kinds):
        return None
    if crowd >= 5:
        return "same change to several papers in one journal"
    why = []
    for k in kinds:
        if k == "title":
            a, b = x.get("openalex_title") or "", detail.get("title_after") or ""
            na, nb = (re.sub(r"\W+", " ", re.sub(r"<[^>]+>|&\w+;", " ", t)).lower().strip() for t in (a, b))
            if not a:
                return None
            if na == nb:
                continue                        # OpenAlex already shows the new title, so there is nothing to compare
            same = difflib.SequenceMatcher(None, na, nb).ratio()
            if same < 0.9 or re.findall(r"\d+", na) != re.findall(r"\d+", nb) or len(NEG.findall(na)) != len(NEG.findall(nb)):
                return None
            why.append("spelling or formatting of the title")
        elif k in ("author names or order", "authors added or removed"):
            old, new = surnames(x.get("openalex_authors")), surnames(detail.get("authors_after"))
            if not old or len(x.get("openalex_authors") or []) >= 25:
                return None
            if old == new and k == "author names or order":
                why.append("spelling of author names")
            elif old != new:
                return None
        elif k in ("abstract", "abstract removed"):
            if (x.get("cites") or 0) >= 20:
                return None                     # can't see the old abstract, so only well-cited papers are worth a look
            why.append("abstract refiled on a little-cited paper")
    return "; ".join(why) or "the older version isn't available to compare"


def triage(c, limit=1500):
    """Set routine changes aside so the review list holds only what a person should judge. Nothing is deleted."""
    rows = c.execute("SELECT id, doi, kinds, detail, journal FROM cand WHERE status='new' AND issue IS NULL ORDER BY day DESC LIMIT ?", (limit,)).fetchall()
    crowd = {}
    for _, _, k, _, j in rows:
        crowd[(j, k)] = crowd.get((j, k), 0) + 1
    extra, n = enrich(c, [r[1] for r in rows]), 0
    for _id, doi, k, detail, j in rows:
        x, d = extra.get(doi), json.loads(detail)
        if x is None and crowd[(j, k)] < 5:
            continue                            # OpenAlex didn't answer for this one: try again tomorrow
        why = routine(json.loads(k), d, x or {}, crowd[(j, k)] if j else 0)
        if why:
            d["set_aside"] = why
            c.execute("UPDATE cand SET status='routine', detail=? WHERE id=?", (json.dumps(d), _id))
            n += 1
    c.commit()
    log(f"shadow: {n} of {len(rows)} waiting flags set aside as routine")


def review(c):
    """Everything that isn't routine: settled, published, waiting, or on the standing list. See autoreview.py."""
    import autoreview
    autoreview.run(c, "shadow")


def publish_site(c):
    since = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()
    days = c.execute("SELECT day, records, first_seen, compared, changed, announced, bulk, kinds FROM stats "
                     "ORDER BY day DESC LIMIT 60").fetchall()
    kinds = {}
    for r in days:
        if r[0] >= since:
            for k, v in json.loads(r[7] or "{}").items():
                kinds[k] = kinds.get(k, 0) + v
    watched = sum(c.execute(f"SELECT COUNT(*) FROM f{i}.fp").fetchone()[0] for i in range(SHARDS))
    pubs = [{"publisher": p, "candidates": n} for p, n in c.execute(
        "SELECT publisher, COUNT(*) FROM cand WHERE day>=? GROUP BY publisher ORDER BY 2 DESC LIMIT 15", (since,))]
    approved = [{"doi": d, "day": dy, "severity": s, "kinds": json.loads(k), "detail": json.loads(dt),
                 "publisher": p, "journal": j} for d, dy, s, k, dt, p, j in c.execute(
        "SELECT doi, day, sev, kinds, detail, publisher, journal FROM cand WHERE status='approved' ORDER BY day DESC")]
    out = {"updated": now_iso(), "records_watched": watched,
           "live_since": kv_get(c, "live_start"), "baseline_back_to": kv_get(c, "back_day"),
           "days": [{"day": r[0], "records": r[1], "first_seen": r[2], "compared": r[3], "changed": r[4],
                     "announced": r[5], "bulk": r[6]} for r in days],
           "kinds_30d": kinds,
           "review": {s: c.execute("SELECT COUNT(*) FROM cand WHERE status=?", (s,)).fetchone()[0]
                      for s in ("new", "in review", "approved", "rejected", "routine")},
           "own_record_marks": {"since_start": c.execute("SELECT COUNT(*) FROM marks").fetchone()[0],
                                "last_30d": c.execute("SELECT COUNT(*) FROM marks WHERE first_seen>=?", (since,)).fetchone()[0],
                                "never_announced": c.execute("SELECT COUNT(*) FROM marks WHERE checked IS NOT NULL AND notice=0").fetchone()[0]},
           "publishers_30d": pubs, "approved": approved}
    os.makedirs(SITE, exist_ok=True)
    with open(os.path.join(SITE, "shadow.json"), "w") as f:
        json.dump(out, f, separators=(",", ":"))
    log(f"shadow: wrote shadow.json ({watched:,} records watched)")


def run(minutes):
    c = db()
    b = Budget(minutes)
    live(c, b)      # first, and usually minutes: the day's re-filings
    backfill(c, b)  # whatever time is left
    Budget(20)      # fresh allowance for the lookups and issues below
    for step in (overdue, triage, review, publish_site):
        try:
            step(c)
        except Exception as e:
            log(f"shadow: {step.__name__} failed: {e}")


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 60)
