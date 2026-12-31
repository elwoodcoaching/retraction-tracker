"""Track papers that vanish, and papers that come back.

Three checks:
  1. Withdrawals and removals. Crossref "withdrawal" and "removal" notices
     (pulled by notices.py) and Retraction Watch entries marked "Removed" or
     "Notice - Limited or No Information": the paper is gone, and the notice
     says little or nothing about why.
  2. Republished after retraction. For each retracted, withdrawn or removed
     paper, look through its first and last authors' later work in OpenAlex
     for a paper with the same title or the same abstract under a new DOI.
  3. Dead pages (daily job). Follow each watched paper's DOI to its page.
     A page that has been missing (404 or 410) or reads "removed" or
     "withdrawn" on three checks at least a week apart, with no notice on
     record, is logged as a candidate for review. Pages that block robots
     (403, 429, timeouts) are never counted as missing.
"""
import concurrent.futures as cf
import datetime
import json
import re
import sys

from common import whole_site_gone, kv_get, kv_set, Budget, db, get, log, norm_doi, notice_since, now_iso, openalex, today

WORD = re.compile(r"[a-z0-9]+")
STOP = set("a an the of and or in on for to with by from at as is are was were be this that its their our "
           "study analysis evidence effect effects role case".split())
PREPRINT_HOSTS = ("ssrn", "arxiv", "research square", "researchsquare", "psyarxiv", "osf", "preprints.org",
                  "socarxiv", "medrxiv", "biorxiv", "zenodo", "figshare", "repec", "nber")
GONE_TEXT = re.compile(r"(this (article|paper|chapter) (has been|was) (removed|withdrawn)|"
                       r"article (has been )?(removed|withdrawn)|the (page|article) you (are looking for|requested) "
                       r"(could not be found|does not exist|is not available)|doi not found)", re.I)


def words(s):
    return [w for w in WORD.findall((s or "").lower()) if w not in STOP and len(w) > 2]


def jacc(a, b):
    a, b = set(a), set(b)
    return len(a & b) / len(a | b) if a and b else 0.0


def shingles(s, k=5):
    w = words(s)
    return {" ".join(w[i:i + k]) for i in range(max(0, len(w) - k + 1))}


def abstract(ii):
    if not ii:
        return ""
    return " ".join(w for _, w in sorted((p, w) for w, ps in ii.items() for p in ps))


SEL = "id,doi,title,publication_date,abstract_inverted_index,authorships,primary_location,type"


def candidates(c):
    """Retracted, withdrawn or removed papers in scope, with the date they went."""
    rows = c.execute("""SELECT n.target_doi, MIN(n.date), GROUP_CONCAT(DISTINCT n.kind) FROM notices n
        JOIN scope s ON s.doi=n.target_doi WHERE n.kind IN ('Retraction','Withdrawal','Removal')
        GROUP BY n.target_doi
        UNION
        SELECT r.target_doi, MIN(r.date), 'Retraction' FROM rw r JOIN scope s ON s.doi=r.target_doi
        WHERE r.nature='Retraction' GROUP BY r.target_doi""").fetchall()
    out = {}
    for doi, dt, kind in rows:
        if doi not in out or (dt and (out[doi][0] is None or dt < out[doi][0])):
            out[doi] = (dt, kind)
    return out


def _work(doi):
    d = openalex("works", filter=f"doi:{doi}", select=SEL)
    r = (d or {}).get("results") or []
    return doi, (r[0] if r else None)


def _later(aid, since, cap=1000):
    """The author's works from `since` on, paged (prolific authors have hundreds).
    None if any page fails, so the paper is retried rather than marked clean."""
    out, page = [], 1
    while len(out) < cap:
        d = openalex("works", filter=f"author.id:{aid},from_publication_date:{since}", select=SEL,
                     page=str(page), **{"per-page": "200"})
        if d is None:
            return None
        res = d.get("results") or []
        out += res
        if len(res) < 200:
            break
        page += 1
    return out


def republished(c, b, per_run=1500, workers=4):
    c.execute("""CREATE TABLE IF NOT EXISTS main.republish(doi TEXT PRIMARY KEY, checked TEXT, gone TEXT,
                 match_doi TEXT, match_title TEXT, match_date TEXT, match_venue TEXT, title_sim REAL,
                 abs_sim REAL, timing TEXT) WITHOUT ROWID""")
    cands = candidates(c)
    todo = [d for d in cands if not c.execute("SELECT 1 FROM republish WHERE doi=?", (d,)).fetchone()][:per_run]
    log(f"vanish: {len(todo)} gone papers to look for elsewhere")
    with cf.ThreadPoolExecutor(workers) as ex:
        for i in range(0, len(todo), workers * 5):
            if not b.left():
                break
            for doi, w in ex.map(_work, todo[i:i + workers * 5]):
                gone, _kind = cands[doi]
                best, failed = None, False
                if w:
                    t0, a0 = words(w.get("title")), shingles(abstract(w.get("abstract_inverted_index")))
                    au = [a for a in (w.get("authorships") or []) if (a.get("author") or {}).get("id")]
                    ids = list(dict.fromkeys([au[0]["author"]["id"].rsplit("/", 1)[-1], au[-1]["author"]["id"].rsplit("/", 1)[-1]])) if au else []
                    since = w.get("publication_date") or "2005-01-01"
                    failed = False
                    for aid in ids:
                        later = _later(aid, since)
                        if later is None:
                            failed = True  # lookup failed: try this paper again next run
                            break
                        for x in later:
                            xd = norm_doi(x.get("doi"))
                            if not xd or xd == doi or x.get("id") == w.get("id"):
                                continue
                            xt = x.get("title") or ""
                            if re.match(r"\s*(retract|withdraw|correction|erratum|corrigendum|expression of concern|"
                                        r"notice of|removal)", xt, re.I):
                                continue
                            venue = (((x.get("primary_location") or {}).get("source") or {}).get("display_name") or "")
                            if any(h in (venue + " " + xd).lower() for h in PREPRINT_HOSTS) or x.get("type") in ("preprint", "dataset"):
                                continue
                            ts = jacc(t0, words(xt))
                            ab = shingles(abstract(x.get("abstract_inverted_index")))
                            asim = len(a0 & ab) / len(a0 | ab) if a0 and ab else 0.0
                            # Same paper: near-identical title, or a largely shared abstract (a new title).
                            if re.sub(r"\.pub\d+$", "", xd) == re.sub(r"\.pub\d+$", "", doi):
                                continue  # a new version of the same record (e.g. an updated Cochrane review)
                            if (ts >= 0.9 and (asim >= 0.3 or not a0 or not ab)) or asim >= 0.5:
                                score = max(ts, asim)
                                if not best or score > best[0]:
                                    best = (score, xd, xt, x.get("publication_date"), venue, ts, asim)
                if not w or failed:
                    continue
                timing = None
                if best and gone:
                    timing = "after" if (best[3] or "") > gone else "before"
                c.execute("INSERT OR REPLACE INTO republish VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (doi, now_iso(), gone, *(best[1:5] if best else (None,) * 4),
                           best[5] if best else None, best[6] if best else None, timing))
            c.commit()
    log("vanish: republished " + str(c.execute(
        "SELECT timing, COUNT(*) FROM republish WHERE match_doi IS NOT NULL GROUP BY timing").fetchall()))


def _landing(doi):
    raw = get(f"https://doi.org/{doi}", raw=True, timeout=40, tries=1,
              headers={"Accept": "text/html", "User-Agent": "Mozilla/5.0 (compatible; AsturiasIntegrityTracker/1.0)"})
    if raw is None:
        return doi, "missing-or-blocked"  # get() returns None on 404 and on 403/410; told apart below
    txt = raw[:400000].decode("utf-8", "replace")
    return doi, "gone-text" if GONE_TEXT.search(txt) else "ok"


def _status(doi):
    """HTTP status only, so a robot block (403) is never read as a missing paper."""
    import urllib.error
    import urllib.request
    try:
        req = urllib.request.Request(f"https://doi.org/{doi}", method="HEAD",
                                     headers={"User-Agent": "Mozilla/5.0 (compatible; AsturiasIntegrityTracker/1.0)"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return None


def pages(c, b, per_run=4000, workers=6):
    """Watched papers: prominent ones, papers by authors with repeat retractions,
    and every paper with a notice. Rechecked about monthly."""
    c.execute("""CREATE TABLE IF NOT EXISTS main.landing(doi TEXT PRIMARY KEY, checked TEXT, state TEXT,
                 strikes INTEGER DEFAULT 0, first_strike TEXT, logged INTEGER DEFAULT 0) WITHOUT ROWID""")
    month_ago = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()
    if not kv_get(c, "late_fixed_landing"):  # one-time: some "blocked" pages were only out of time, so look again
        c.execute("UPDATE landing SET checked='2000-01-01' WHERE state='blocked'")
        kv_set(c, "late_fixed_landing", 1)
    todo = [r[0] for r in c.execute("""SELECT s.doi FROM scope s
        LEFT JOIN landing l ON l.doi=s.doi
        LEFT JOIN prominence p ON p.doi=s.doi
        LEFT JOIN priority q ON q.doi=s.doi
        WHERE (p.prominent=1 OR q.doi IS NOT NULL OR s.cites>=100)
          AND (l.checked IS NULL OR l.checked<? OR l.strikes>0)
        ORDER BY l.strikes DESC, COALESCE(q.score,0) DESC, s.cites DESC LIMIT ?""", (month_ago, per_run))]
    log(f"vanish: {len(todo)} paper pages to check")
    with cf.ThreadPoolExecutor(workers) as ex:
        for i in range(0, len(todo), 60):
            if not b.left(60):  # leave the last batch time to finish, or its papers would be recorded as blocked
                break
            batch = todo[i:i + 60]
            for doi, st in ex.map(_landing, batch):
                if st == "missing-or-blocked":
                    if not b.left(5):
                        continue  # out of time, so nothing was learned about this paper
                    code = _status(doi)
                    st = "missing" if code in (404, 410) else "blocked"
                row = c.execute("SELECT strikes, first_strike, checked FROM landing WHERE doi=?", (doi,)).fetchone()
                strikes, first, last = row if row else (0, None, None)
                if st in ("missing", "gone-text"):
                    week_ago = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
                    if not last or strikes == 0 or (last or "") < week_ago:
                        strikes += 1
                    first = first or now_iso()
                elif st == "ok":
                    strikes, first = 0, None
                c.execute("INSERT OR REPLACE INTO landing(doi,checked,state,strikes,first_strike,logged) "
                          "VALUES(?,?,?,?,?,COALESCE((SELECT logged FROM landing WHERE doi=?),0))",
                          (doi, now_iso(), st, strikes, first, doi))
                if strikes >= 3 and not notice_since(c, doi, "1900-01-01", 0):
                    if not c.execute("SELECT logged FROM landing WHERE doi=?", (doi,)).fetchone()[0] \
                            and not whole_site_gone(c, "landing", doi, ("missing", "gone-text")):
                        c.execute("""INSERT INTO changes(doi,kind,detected,severity,summary,detail,evidence)
                                     VALUES(?,?,?,?,?,?,?)""",
                                  (doi, "vanished", now_iso(), 3, "Paper's page gone, with no notice on record",
                                   json.dumps({"page_state": st, "first_seen_gone": first, "checks": strikes}),
                                   json.dumps({"doi_link": f"https://doi.org/{doi}",
                                               "archived_copy": f"https://web.archive.org/web/https://doi.org/{doi}"})))
                        c.execute("UPDATE landing SET logged=1 WHERE doi=?", (doi,))
            c.commit()
    log("vanish: pages " + str(c.execute("SELECT state, COUNT(*) FROM landing GROUP BY state").fetchall()))


def run(minutes, check_pages=True):
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS main.priority(doi TEXT PRIMARY KEY, score REAL, why TEXT) WITHOUT ROWID")
    b = Budget(minutes)
    republished(c, Budget(minutes * (0.5 if check_pages else 1)))
    if check_pages:
        pages(c, b)


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 30)
