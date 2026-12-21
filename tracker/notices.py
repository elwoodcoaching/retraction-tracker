"""Collect announced notices for papers in scope.

Two sources:
  * Crossref: every correction, erratum, corrigendum and retraction notice
    that a publisher has linked to the paper it amends ("update-to").
  * The Retraction Watch database (published openly by Crossref), which adds
    expressions of concern and the stated reasons.

Each daily run asks Crossref only for notices indexed since the last run.
"""
import csv
import io
import sys
import time

from common import (FIELDS, Budget, crossref, db, get, kv_get, kv_set, log,
                    norm_doi, openalex, src_id, today)

TYPES = ["correction", "erratum", "corrigendum", "retraction"]
# Smaller notice types, pulled whole on their first run (a few thousand each).
# Withdrawals and removals are how papers vanish: they are kept as their own
# kinds, so the retraction series stays comparable with earlier years.
EXTRA_TYPES = ["withdrawal", "removal", "expression_of_concern", "partial_retraction"]
KIND = {"correction": "Correction", "erratum": "Correction", "corrigendum": "Correction",
        "retraction": "Retraction", "removal": "Removal", "withdrawal": "Withdrawal",
        "expression_of_concern": "Concern", "partial_retraction": "Partial retraction"}


def _created(it):
    try:
        return it["created"]["date-time"][:10]
    except Exception:
        return None


def notice_date(it, upd):
    """Best date for a notice: a full year-month-day wins over a year-only date.
    Some publishers fill the update's date with the original paper's date; when
    that is more than 30 days before the notice itself was registered, the
    registration date is used instead."""
    d = _notice_date(it, upd)
    cr = _created(it)
    if d and cr:
        import datetime as _dt
        try:
            if (_dt.date.fromisoformat(cr) - _dt.date.fromisoformat(d)).days > 30:
                return cr
        except ValueError:
            pass
    return d


def _notice_date(it, upd):
    best = None
    for src in (upd.get("updated"), it.get("created")):
        try:
            parts = src["date-parts"][0]
            if not parts or not parts[0] or parts[0] <= 1950:
                continue
            y, m, d = (parts + [1, 1])[:3]
            iso = f"{y:04d}-{m:02d}-{d:02d}"
            if len(parts) >= 3:
                return iso
            best = best or iso
        except Exception:
            pass
    return best


def _pull_window(c, b, flt, key):
    """Page through one filtered window with a cursor; resumable via key."""
    cur = kv_get(c, key, "*")
    got = 0
    while b.left() and cur:
        d = crossref("works", filter=flt, rows="1000", cursor=cur,
                     select="DOI,update-to,container-title,created")
        if not d:
            return False, got
        items = d["message"].get("items", [])
        rows = []
        for it in items:
            for u in it.get("update-to") or []:
                tgt = norm_doi(u.get("DOI"))
                kind = KIND.get(u.get("type") or "")
                if tgt and kind:
                    nd = norm_doi(it["DOI"])
                    # A paper marked as its own notice (common for Elsevier "RETRACTED"/"WITHDRAWN"
                    # flags) carries the paper's publication date, not the notice's: leave it undated.
                    rows.append((nd, tgt, kind, None if nd == tgt else notice_date(it, u),
                                 (it.get("container-title") or [""])[0][:200]))
        c.executemany("INSERT OR IGNORE INTO notices VALUES(?,?,?,?,?)", rows)
        got += len(rows)
        cur = d["message"].get("next-cursor") if items else None
        kv_set(c, key, cur)
    return cur is None, got


def pull_crossref(c, b):
    """First run: every notice, one creation year at a time (Crossref cursors
    are unreliable over very long result sets). Later runs: only notices
    indexed since the previous run."""
    since = kv_get(c, "notices_since")
    this_year = int(today()[:4])
    for t in TYPES:
        if since:
            windows = [(f"update-type:{t},from-index-date:{since}", f"nc_{t}_inc")]
        else:
            done_years = set(kv_get(c, f"nc_{t}_years", []))
            windows = [(f"update-type:{t},from-created-date:{y}-01-01,until-created-date:{y}-12-31", f"nc_{t}_{y}")
                       for y in range(2000, this_year + 1) if y not in done_years]
            if 1999 not in done_years:  # 1999 stands for "everything before 2000"
                windows.insert(0, (f"update-type:{t},until-created-date:1999-12-31", f"nc_{t}_old"))
        for flt, key in windows:
            ok, got = _pull_window(c, b, flt, key)
            if not ok:
                log(f"notices: {flt}: +{got}, unfinished; resuming next run")
                return False
            kv_set(c, key, "*")
            if not since:
                y = flt.split("from-created-date:")[1][:4] if "from-created-date" in flt else "1999"
                kv_set(c, f"nc_{t}_years", sorted(set(kv_get(c, f"nc_{t}_years", [])) | {int(y)}))
            log(f"notices: {flt}: +{got}")
    for t in EXTRA_TYPES:
        if kv_get(c, f"nc_{t}_full") and since:
            flt, key = f"update-type:{t},from-index-date:{since}", f"nc_{t}_inc"
        else:
            flt, key = f"update-type:{t}", f"nc_{t}_all"
        ok, got = _pull_window(c, b, flt, key)
        if not ok:
            log(f"notices: {flt}: +{got}, unfinished; resuming next run")
            return False
        kv_set(c, key, "*")
        kv_set(c, f"nc_{t}_full", True)
        log(f"notices: {flt}: +{got}")
    kv_set(c, "notices_since", today())
    return True


def pull_retraction_watch(c, force=False):
    """Refresh the Retraction Watch table once a week."""
    last = kv_get(c, "rw_refreshed")
    if last and not force and time.time() - time.mktime(time.strptime(last, "%Y-%m-%d")) < 6 * 86400:
        return
    raw = get("https://api.labs.crossref.org/data/retractionwatch", {"mailto": "research@asturiasproject.com"},
              timeout=600, raw=True)
    if not raw:
        log("notices: Retraction Watch download failed")
        return
    have = {r[1] for r in c.execute("PRAGMA table_info(rw)")}
    for col in ("publisher", "notice_doi", "orig_date", "country", "authors", "title"):
        if col not in have:
            c.execute(f"ALTER TABLE rw ADD COLUMN {col} TEXT")
    c.execute("DELETE FROM rw")
    rows = []
    for r in csv.DictReader(io.StringIO(raw.decode("utf-8", "replace"))):
        doi = norm_doi(r.get("OriginalPaperDOI"))
        if not doi or doi in ("unavailable", "na"):
            continue
        dt = (r.get("RetractionDate") or "").split(" ")[0]
        try:
            m, d, y = dt.split("/")
            dt = f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
        except Exception:
            dt = None
        od = (r.get("OriginalPaperDate") or "").split(" ")[0]
        try:
            m, d, y = od.split("/")
            od = f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
        except Exception:
            od = None
        rows.append((doi, r.get("RetractionNature"), dt, r.get("Reason", "")[:600],
                     r.get("Subject", "")[:300], r.get("Journal", "")[:200], (r.get("Publisher") or "")[:200],
                     norm_doi(r.get("RetractionDOI")), od, (r.get("Country") or "")[:200],
                     (r.get("Author") or "")[:600], (r.get("Title") or "")[:400]))
    c.executemany("INSERT INTO rw(target_doi,nature,date,reasons,subject,journal,publisher,notice_doi,orig_date,"
                  "country,authors,title) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    kv_set(c, "rw_refreshed", today())
    log(f"notices: Retraction Watch rows {len(rows)}")


_DOI_OK = __import__("re").compile(r"^10\.\d{4,9}/\S+$")


def _lookup(chunk):
    # One malformed DOI (say "10.1/x") makes OpenAlex return nothing for the whole batch, so leave those out.
    ok = [d for d in chunk if _DOI_OK.match(d)]
    if not ok:
        return chunk, {"results": []}
    return chunk, openalex("works", filter="doi:" + "|".join(ok),
                           select="doi,title,publication_year,cited_by_count,primary_topic,primary_location,type",
                           **{"per-page": "50"})


def classify_unknown_targets(c, b, workers=4):
    """Look up papers named in notices that the scope walk hasn't reached yet."""
    import concurrent.futures as cf
    todo = [r[0] for r in c.execute("""
        SELECT DISTINCT target_doi FROM (
          SELECT target_doi FROM notices UNION SELECT target_doi FROM rw)
        WHERE target_doi NOT IN (SELECT doi FROM scope)
          AND target_doi NOT IN (SELECT doi FROM outscope)""")]
    log(f"notices: {len(todo)} amended papers to classify")
    chunks = [todo[i:i + 50] for i in range(0, len(todo), 50)]
    done = 0
    with cf.ThreadPoolExecutor(workers) as ex:
        for start in range(0, len(chunks), workers * 10):
            if not b.left():
                break
            for chunk, d in ex.map(_lookup, chunks[start:start + workers * 10]):
                if d is None:
                    continue  # failed lookup: try again next run
                found = set()
                for w in d.get("results", []):
                    doi = norm_doi(w.get("doi"))
                    found.add(doi)
                    pt = w.get("primary_topic") or {}
                    field = int(str((pt.get("field") or {}).get("id", "0")).rsplit("/", 1)[-1] or 0)
                    yr = w.get("publication_year") or 0
                    if field in FIELDS and w.get("type") == "article" and 2005 <= yr <= 2025:
                        sid = src_id(c, (w.get("primary_location") or {}).get("source"))
                        c.execute("INSERT OR IGNORE INTO scope(doi,field,year,cites,src) VALUES(?,?,?,?,?)",
                                  (doi, field, yr, w.get("cited_by_count") or 0, sid))
                        c.execute("INSERT OR IGNORE INTO titles VALUES(?,?)", (doi, (w.get("title") or "")[:400]))
                    else:
                        c.execute("INSERT OR IGNORE INTO outscope VALUES(?)", (doi,))
                        c.execute("INSERT OR REPLACE INTO nfield VALUES(?,?,?,?,?,?,?)", _nf_row(w))
                for doi in set(chunk) - found:
                    c.execute("INSERT OR IGNORE INTO outscope VALUES(?)", (doi,))
                done += len(chunk)
            c.commit()
            if done % 20000 < workers * 500:
                log(f"notices: classified {done} of {len(todo)}")
    log(f"notices: classified {done} amended papers this run")


def _nf_row(w):
    pt = w.get("primary_topic") or {}
    src = (w.get("primary_location") or {}).get("source") or {}
    return (norm_doi(w.get("doi")), (pt.get("field") or {}).get("display_name"), (pt.get("domain") or {}).get("display_name"),
            w.get("publication_year"), w.get("cited_by_count") or 0, (w.get("title") or "")[:400], (src.get("display_name") or "")[:200])


def fill_recent_fields(c, b, days=400, workers=4):
    """Record field and domain for every paper named in a notice of the past `days`, in any field,
    so the site can show all fields. Papers in scope are social science or psychology already."""
    import concurrent.futures as cf
    import datetime as _dt
    since = (_dt.date.today() - _dt.timedelta(days=days)).isoformat()
    todo = [r[0] for r in c.execute("""SELECT target_doi FROM notices WHERE date >= ? AND date <= date('now', '+1 day')
        AND target_doi NOT IN (SELECT doi FROM scope)
        AND target_doi NOT IN (SELECT doi FROM nfield WHERE domain IS NOT NULL)
        GROUP BY target_doi ORDER BY MAX(date) DESC""", (since,))]
    log(f"notices: {len(todo)} recent amended papers to tag with a field")
    chunks = [todo[i:i + 50] for i in range(0, len(todo), 50)]
    done = 0
    with cf.ThreadPoolExecutor(workers) as ex:
        for start in range(0, len(chunks), workers * 10):
            if not b.left():
                break
            for chunk, d in ex.map(_lookup, chunks[start:start + workers * 10]):
                if d is None:
                    continue
                found = set()
                for w in d.get("results", []):
                    r = _nf_row(w)
                    found.add(r[0])
                    c.execute("INSERT OR REPLACE INTO nfield VALUES(?,?,?,?,?,?,?)", r)
                for doi in set(chunk) - found:  # not in OpenAlex yet: asked again on later runs
                    c.execute("INSERT OR IGNORE INTO nfield VALUES(?,NULL,NULL,NULL,0,'','')", (doi,))
                done += len(chunk)
            c.commit()
    log(f"notices: tagged {done} recent amended papers with a field")


def run(minutes):
    c = db()
    # The first full backlog takes more than one run; each run picks up where the last stopped.
    # Tagging recent papers with a field has its own allowance, ahead of the long backlog, so the
    # all-fields board is never starved by it.
    tag = min(7, minutes * 0.35)
    b = Budget(minutes - tag)
    pull_retraction_watch(c)
    pull_crossref(c, b)
    fill_recent_fields(c, Budget(tag))
    classify_unknown_targets(c, b)


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 60)
