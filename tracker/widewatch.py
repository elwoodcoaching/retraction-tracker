"""Wide watch: quiet removals in EVERY field, not only social science and psychology.

The main tracker's page checks cover two fields. This job runs the same page and DOI checks (pagewatch.py)
on its own list, kept in its own database, so it never slows the main tracker. The list, in order of priority:

  1. Papers pulled in the past with no separate notice (seed/lookback.csv.gz), to find their archived copies.
  2. Papers in the 200 journals and proceedings with the most retractions since 2015, newest first. Quiet
     removals cluster where announced ones do. Includes papers published this year.
  3. The most-cited 1% of papers in every field since 2005 (about 1.3 million), then the rest of the top 5%.

Publishers that block automated visits can't be page-checked. Once a publisher has blocked nearly every try, its
pages are skipped and retried monthly; its DOI records and Crossref records are still watched.

A change is a candidate only if Crossref, asked at that moment, lists no notice for the paper. Candidates go to
the private review queue. Only counts, and changes a person has approved, are published (data/integrity/wide.json).

Usage: python widewatch.py MINUTES
"""
import csv
import datetime
import gzip
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse

import deepread
import ghosts
import pagewatch
from common import Budget, crossref, db, kv_get, kv_set, log, norm_doi, now_iso, openalex, src_id, today

HERE = os.path.dirname(os.path.abspath(__file__))
SITE = os.environ.get("TRACKER_SITE_DATA", "data/integrity")
SELECT = "doi,publication_year,cited_by_count,primary_topic,primary_location"
KINDS = "type:article|review|conference-paper,has_doi:true"
PER_JOURNAL = 6000   # newest papers taken from each high-retraction journal
JOURNALS = 200
RETRY_DAYS = 30


# ---------------------------------------------------------------- the list

def add(c, works, score=None, why=None):
    n = 0
    for w in works:
        doi = norm_doi(w.get("doi"))
        if not doi:
            continue
        field = int(str((((w.get("primary_topic") or {}).get("field")) or {}).get("id", "0")).rsplit("/", 1)[-1] or 0)
        c.execute("""INSERT INTO scope(doi,field,year,cites,src,oa_pdf) VALUES(?,?,?,?,?,NULL)
                     ON CONFLICT(doi) DO UPDATE SET cites=excluded.cites""",
                  (doi, field, w.get("publication_year"), w.get("cited_by_count") or 0,
                   src_id(c, (w.get("primary_location") or {}).get("source"))))
        if score:
            c.execute("INSERT OR IGNORE INTO priority(doi,score,why) VALUES(?,?,?)", (doi, score, why))
        n += 1
    return n


def lookback(c):
    f = os.path.join(HERE, "seed", "lookback.csv.gz")
    if kv_get(c, "lookback") == 1 or not os.path.exists(f):
        return
    with gzip.open(f, "rt", newline="") as fh:
        for doi, year in csv.reader(fh):
            c.execute("INSERT OR IGNORE INTO scope(doi,field,year,cites) VALUES(?,0,?,0)", (doi, int(year or 0) or None))
            c.execute("INSERT OR REPLACE INTO priority(doi,score,why) VALUES(?,?,?)", (doi, 3, "pulled earlier, no separate notice"))
    kv_set(c, "lookback", 1)


def walk(c, b, key, flt, score=None, why=None, cap=None, sort=None):
    """One resumable pass through a filtered list. Returns True when finished."""
    st = kv_get(c, key) or {"cursor": "*", "n": 0}
    while st["cursor"] and b.left():
        p = {"filter": flt, "select": SELECT, "per-page": "200", "cursor": st["cursor"]}
        if sort:
            p["sort"] = sort
        d = openalex("works", **p)
        if not d:
            return False
        st["n"] += add(c, d.get("results", []), score, why)
        st["cursor"] = (d.get("meta") or {}).get("next_cursor") if d.get("results") else None
        if cap and st["n"] >= cap:
            st["cursor"] = None
        kv_set(c, key, st)
    return not st["cursor"]


def build_list(c, b):
    lookback(c)
    hot = kv_get(c, "hot")
    if not hot or hot["on"] < (datetime.date.today() - datetime.timedelta(days=30)).isoformat():
        d = openalex("works", filter=f"{KINDS},is_retracted:true,publication_year:2015-{today()[:4]}",
                     group_by="primary_location.source.id", **{"per-page": "200"})
        if d and d.get("group_by"):
            hot = {"on": today(), "ids": [[g["key"].rsplit("/", 1)[-1], g["key_display_name"], g["count"]]
                                          for g in d["group_by"] if "/S" in str(g["key"])][:JOURNALS]}
            kv_set(c, "hot", hot)
            for (k,) in c.execute("SELECT k FROM kv WHERE k LIKE 'hotj_%'").fetchall():
                c.execute("DELETE FROM kv WHERE k=?", (k,))  # monthly: pick up this year's new papers
    done = 0
    for sid, name, n in (hot or {}).get("ids", []):
        if not b.left():
            break
        done += walk(c, b, f"hotj_{sid}", f"{KINDS},primary_location.source.id:{sid}", 2, "journal with many retractions",
                     PER_JOURNAL, "publication_date:desc")
    if hot and done == len(hot["ids"]):
        if walk(c, b, "top1", f"{KINDS},citation_normalized_percentile.is_in_top_1_percent:true,publication_year:2005-{today()[:4]}"):
            walk(c, b, "top5", f"{KINDS},citation_normalized_percentile.value:>0.95,publication_year:2005-{today()[:4]}")
    c.commit()
    log(f"wide: {c.execute('SELECT COUNT(*) FROM scope').fetchone()[0]:,} papers on the list; "
        f"{done} of {len((hot or {}).get('ids', []))} high-retraction journals loaded")


# ---------------------------------------------------------------- the checks

_live = {}
DEEP = {"stats": None}


def live_notice(c, doi, *_a, **_k):
    """Does Crossref list a notice for this paper right now? If Crossref can't be reached the answer is yes, so
    nothing is logged on a guess: it will come up again on the next check."""
    if doi not in _live:
        d = crossref("works/" + urllib.parse.quote(doi, safe="/"))
        if not d:
            return True
        m = d["message"]
        _live[doi] = bool(m.get("updated-by")) or bool(re.match(r"[\W_]*(retracted|withdrawn|removed)\b",
                                                                " ".join(m.get("title") or []), re.I))
    return _live[doi]


def blocked_prefixes(c):
    """DOI prefixes (publishers) that have refused nearly every page check."""
    return {p for p, n, bl in c.execute("""SELECT substr(doi,1,instr(doi,'/')-1) p, COUNT(*), SUM(state='blocked')
                                           FROM pw_page GROUP BY p""") if n >= 40 and bl >= 0.95 * n}


def due(c, table, limit, extra_where=""):
    now = datetime.datetime.utcnow()
    hot, cold = ((now - datetime.timedelta(days=d)).isoformat() for d in (pagewatch.HOT_DAYS, pagewatch.COLD_DAYS))
    skip = blocked_prefixes(c) if table == "pw_page" else set()
    out = []
    for doi, checked in c.execute(f"""SELECT s.doi, t.checked FROM scope s LEFT JOIN {table} t ON t.doi=s.doi
            LEFT JOIN priority q ON q.doi=s.doi
            WHERE t.doi IS NULL OR t.strikes>0 OR t.checked < CASE WHEN q.score>=3 THEN ? ELSE ? END
            ORDER BY COALESCE(t.strikes,0)>0 DESC, (t.doi IS NULL) DESC, COALESCE(q.score,0) DESC, s.cites DESC""", (hot, cold)):
        if doi.split("/", 1)[0] in skip and (checked is None or checked > cold):
            continue
        out.append(doi)
        if len(out) >= limit:
            break
    return out


def write_site(c):
    q = lambda s, *a: c.execute(s, a).fetchone()[0]
    import publish
    out = {"updated": now_iso(), "papers": q("SELECT COUNT(*) FROM scope"),
           "doi_records": q("SELECT COUNT(*) FROM pw_handle WHERE state='ok'"),
           "pages": dict(c.execute("SELECT state, COUNT(*) FROM pw_page GROUP BY state").fetchall()),
           "vanished": ghosts.stats(c), "text": DEEP["stats"],
           "publishers_blocking": len(blocked_prefixes(c)),
           "review": {s: q("SELECT COUNT(*) FROM changes WHERE status=? AND severity>=2", s)
                      for s in ("new", "in review", "approved", "rejected", "routine")},
           "approved": [{"doi": d, "title": ti, "detected": t[:10], "where": publish.KIND_LABEL.get(k, k), "summary": s, "detail": json.loads(x or "{}"), "evidence": json.loads(e or "{}")}
                        for d, ti, t, k, s, x, e in c.execute("""SELECT ch.doi, ti.title, ch.detected, ch.kind, ch.summary, ch.detail, ch.evidence FROM changes ch
                                                          LEFT JOIN titles ti ON ti.doi=ch.doi WHERE ch.status='approved' ORDER BY ch.detected DESC""")]}
    os.makedirs(SITE, exist_ok=True)
    with open(os.path.join(SITE, "wide.json"), "w") as f:
        json.dump(out, f, separators=(",", ":"))
    log("wide: " + json.dumps({k: v for k, v in out.items() if k != "approved"}))


def run(minutes):
    c = db()
    c.executescript(pagewatch.SCHEMA)
    c.execute("CREATE TABLE IF NOT EXISTS main.priority(doi TEXT PRIMARY KEY, score REAL, why TEXT) WITHOUT ROWID")
    pagewatch.has_notice, pagewatch.due = live_notice, due
    c.commit()
    # The text reader runs alongside: it is mostly waiting on downloads, and writes only to text.sqlite.
    deep = subprocess.Popen([sys.executable, "deepread.py", str(minutes * 0.95)], cwd=HERE)
    for share, name, fn in ((0.25, "vanished papers", ghosts.run),
                            (0.15, "list", build_list),
                            (0.2, "DOI records", lambda c, b: pagewatch.run_handles(c, b, workers=12)),
                            (0.3, "pages", lambda c, b: pagewatch.run_pages(c, b, per_run=60000, workers=16)),
                            (0.05, "archive", pagewatch.run_archive), (0.05, "data", pagewatch.run_data)):
        try:
            fn(c, Budget(minutes * share))
        except Exception as e:
            log(f"wide: {name} stopped: {type(e).__name__}: {e}")
        c.commit()
    try:
        deep.wait(timeout=600)
    except subprocess.TimeoutExpired:
        deep.kill()
        deep.wait()
    try:
        n, DEEP["stats"] = deepread.hand_over(c, pagewatch.log_change)
        log(f"wide: {n} text changes passed to review")
    except Exception as e:
        log(f"wide: text findings could not be collected: {type(e).__name__}: {e}")
    Budget(15)
    try:
        import autoreview
        autoreview.run(c, "wide")
    except Exception as e:
        log(f"wide: review step failed: {e}")
    write_site(c)


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 60)
