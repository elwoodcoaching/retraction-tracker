"""Collect announced notices for papers in scope.

Two sources:
  * Crossref: every correction, erratum, corrigendum and retraction notice
    that a publisher has linked to the paper it amends ("update-to").
  * The Retraction Watch database (published openly by Crossref), which adds
    expressions of concern and the stated reasons.

Each daily run asks Crossref only for notices indexed since the last run.
"""
import csv
import datetime
import glob
import gzip
import io
import os
import re
import sys
import time

import master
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
            if d > cr or (_dt.date.fromisoformat(cr) - _dt.date.fromisoformat(d)).days > 30:
                return cr                       # a later date is the print issue's: the notice was already online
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


HERE = os.path.dirname(os.path.abspath(__file__))
SELECT = "DOI,update-to,updated-by,title,container-title,created,deposited,assertion"
# A record whose whole title is "WITHDRAWN" is a pulled meeting abstract, which is routine. Never dated or counted.
BARE = re.compile(r"^[\W_]*(withdrawn|retracted|removed)[\W_]*(abstract)?[\W_\d]*$", re.I)
_known = None


def known_marks():
    """Papers already marked on their own record by the baseline day. Anything else marked later is new."""
    global _known
    if _known is None:
        _known = set()
        for f in glob.glob(os.path.join(HERE, "seed", "known_*.txt.gz")):
            _known |= {l.split("|")[0] for l in gzip.open(f, "rt").read().split("\n") if l}
    return _known


MONTHS = {m: i + 1 for i, m in enumerate("january february march april may june july august september october november december".split())}


def stated_date(it):
    """Springer writes the date into the paper's own record: "This article was retracted on 2 December 2024"."""
    for a in it.get("assertion") or []:
        m = re.search(r"\bretracted on\s+(\d{1,2}) ([A-Za-z]+) (\d{4})", str(a.get("value") or ""), re.I)
        if m and m[2].lower() in MONTHS:
            return f"{m[3]}-{MONTHS[m[2].lower()]:02d}-{int(m[1]):02d}"
    return None


def self_mark_date(c, it, doi):
    """When was a paper marked on its own record? The mark itself carries the paper's publication date, which is
    no use. Best evidence first: a linked notice (Elsevier files these as errata), then, for a mark never seen
    before, the day the publisher re-filed the record. Otherwise unknown, and left undated."""
    if BARE.match(" ".join(it.get("title") or [])):
        return None
    said_ = stated_date(it)
    if said_:
        return said_
    dep = ((it.get("deposited") or {}).get("date-time") or "")[:10]
    linked = [((u.get("updated") or {}).get("date-time") or "")[:10] for u in it.get("updated-by") or []
              if norm_doi(u.get("DOI")) != doi and u.get("type") in KIND and KIND[u["type"]] != "Concern"]
    linked = [d for d in linked if d]
    if linked:
        return min(max(linked), dep) if dep else max(linked)
    # The seed list holds every mark that existed on 2026-12-20. Anything not on it is newer, even when an earlier
    # version of this tracker already stored it without a date. A date once set is never overwritten.
    known = known_marks()
    if known and doi not in known and kv_get(c, "notices_since"):
        return dep or None
    return None


SAID = re.compile(r"^[\W_]*(?:(?:notice|statement|note)\s+of\s+(?P<a>retraction|withdrawal|removal)\b|(?P<b>retraction|withdrawal|removal)\s+(?:note|notice|statement)\b"
                  r"|(?P<c>retraction)\s*(?:[:\-\u2013\u2014]|$|(?:of|to)\s*:?\s*[\"\u201c\u201d\u201e\u00ab\u2018']))", re.I)


def said(title):
    """What a notice calls itself in its own title, when that is plainer than how it was filed."""
    m = SAID.match(re.sub(r"<[^>]*>", "", " ".join(title or [])).strip())
    return (m["a"] or m["b"] or m["c"]).capitalize() if m else None


PULLED = re.compile(r"retract|withdr|remov|zur[u\u00fc]ckgezogen|r[e\u00e9]tract|retrat|ritratt|violation|duplicate|\u64a4|\u0440\u0435\u0442\u0440\u0430|\u043e\u0442\u0437\u044b", re.I)
AMENDS = re.compile(r"^[\W_]*(?:(?:author|publisher)(?:['\u2019]?s)?\s+)?(correct|errat|corrig|addend|expression of concern|editorial (?:expression|note))|:\s*(?:erratum|correction|corrigendum)\W*$", re.I)
VAGUE = re.compile(r"^[\W_]*(notice|editorial|editor'?s? (?:note|notice)|note|announcement|publisher'?s? (?:note|notice)|statement|notification)\b", re.I)


LABEL = re.compile(r"^[\W_]*(retracted|withdrawn|removed)(\s+(article|chapter|paper|manuscript|abstract))?\s*([\]\):\u201c\"\uff1a.\-\u2013\u2014]|$)", re.I)
LABELS_NOTICES = ("10.1155/", "10.1100/", "10.3390/", "10.3892/", "10.1136/", "10.12659/")   # Hindawi, MDPI, Spandidos, BMJ and Medical Science Monitor title their notices this way


def true_kind(kind, title, doi=""):
    """What a separate notice really is. Its own title settles it when publishers file it wrongly:
      a "Retraction notice" filed as an erratum      -> Retraction (8,500 of them, nearly all Elsevier's)
      an "Erratum" or "Correction to" filed as a retraction  -> Correction
      an ordinary paper filed as a "retraction"      -> None: the link runs backwards, from the paper to its own notice
      "RETRACTED: A comment on X" filed against X    -> None: the comment was retracted, not X (one such link would have put
                                                        the Lancet's 2020 dementia report at the top of the site's list)
    A paper dropped here is still listed if Retraction Watch or PubMed has it."""
    t = re.sub(r"<[^>]*>", "", " ".join(title or [])).strip()
    if kind == "Correction":
        return said(title) or kind
    if kind in ("Retraction", "Withdrawal", "Removal") and LABEL.match(t) and not (doi or "").lower().startswith(LABELS_NOTICES):
        return None
    if kind != "Retraction" or not t or PULLED.search(t):
        return kind
    if AMENDS.search(t):
        return "Concern" if "concern" in t.lower() else "Correction"
    return kind if VAGUE.match(t) else None


def _store(c, items):
    n = 0
    for it in items:
        for u in it.get("update-to") or []:
            tgt = norm_doi(u.get("DOI"))
            kind = KIND.get(u.get("type") or "")
            if not (tgt and kind) or u.get("source") == "retraction-watch" or master.junk(tgt):
                continue                               # Crossref also copies in Retraction Watch's list, which we read whole; 10.5555 is for tests
            nd = norm_doi(it["DOI"])
            own = nd == tgt
            if own and (master.not_a_paper(" ".join(it.get("title") or [])) == 1 or master.junk(nd) or master.ticked_every_box(it)):
                continue                               # "WITHDRAWN: Corrigendum to ...": an amendment was pulled, not a paper
            if not own:
                kind = true_kind(kind, it.get("title"), nd)
                if not kind:
                    continue
            date = self_mark_date(c, it, nd) if own else notice_date(it, u)
            c.execute("INSERT OR IGNORE INTO notices VALUES(?,?,?,?,?)",
                      (nd, tgt, kind, date, (it.get("container-title") or [""])[0][:200]))
            if kind == "Retraction" and not own:        # compared with the paper's own title before it counts (master.vet)
                c.execute("INSERT OR IGNORE INTO vet(notice_doi,target_doi,title,n) SELECT ?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM vetted WHERE notice_doi=? AND target_doi=?)",
                          (nd, tgt, " ".join(it.get("title") or [])[:400], len({u["DOI"].lower() for u in it["update-to"] if u.get("DOI")}), nd, tgt))
            if kind in ("Retraction", "Withdrawal", "Removal") and not own:   # stored as a correction before its title was read
                c.execute("UPDATE notices SET kind=?, date=COALESCE(?,date) WHERE notice_doi=? AND target_doi=? AND kind='Correction'", (kind, date, nd, tgt))
            if own and date:
                c.execute("UPDATE notices SET date=? WHERE notice_doi=? AND target_doi=? AND (date IS NULL OR ?)", (date, nd, tgt, bool(stated_date(it))))
            n += 1
        late_batch(c, it)
    return n


def late_batch(c, it, size=20):
    """Remember any single notice that covers many papers, by the day it was REGISTERED. A journal can announce a
    batch weeks before filing it, and a count by announcement date would never show it as new."""
    n = len({norm_doi(u.get("DOI")) for u in it.get("update-to") or [] if KIND.get(u.get("type") or "") in
             ("Retraction", "Withdrawal", "Removal")})
    if n < size:
        return
    b = kv_get(c, "batches") or {}
    b[norm_doi(it["DOI"])] = {"registered": _created(it), "papers": n, "title": " ".join(it.get("title") or [])[:200],
                              "journal": (it.get("container-title") or [""])[0][:200],
                              "announced": min((d for d in (_notice_date(it, u) for u in it["update-to"]) if d), default=None)}
    kv_set(c, "batches", b)


def load_seed(c):
    """One-off: dates for papers marked on their own record since June 2026, worked out from linked notices."""
    f = os.path.join(HERE, "seed", "marks.csv.gz")
    if kv_get(c, "marks_seed") == 1 or not os.path.exists(f):
        return
    n = 0
    with gzip.open(f, "rt", newline="") as fh:
        for doi, kind, date, journal in csv.reader(fh):
            c.execute("INSERT OR IGNORE INTO notices VALUES(?,?,?,?,?)", (doi, doi, kind, date, journal))
            n += c.execute("UPDATE notices SET date=? WHERE notice_doi=? AND target_doi=? AND (date IS NULL OR date=?)",
                           (date, doi, doi, date)).rowcount
    kv_set(c, "marks_seed", 1)
    log(f"notices: dated {n} papers marked only on their own record")


def load_full(c):
    """One-off: every retraction, withdrawal and removal notice Crossref held on 2026-12-30, checked against its own totals.
    It dates about 5,000 papers that had no date, turns 8,500 retraction notices filed as errata back into retractions, and drops links Crossref copied from Retraction Watch."""
    f = os.path.join(HERE, "seed", "crossref.csv.gz")
    if kv_get(c, "full_seed") == 1 or not os.path.exists(f):
        return
    n = 0
    c.execute("DELETE FROM notices WHERE kind IN ('Retraction','Withdrawal','Removal','Partial retraction')")
    done = kv_get(c, "nd_done") or {}
    kv_set(c, "nd_done", {t: min(d, "2026-12-28") for t, d in done.items()})     # and ask again for the days since
    with gzip.open(f, "rt", newline="", encoding="utf-8") as fh:
        for nd, tgt, kind, date, journal in csv.reader(fh):
            c.execute("INSERT OR REPLACE INTO notices VALUES(?,?,?,?,?)", (nd or tgt, tgt, kind, date or None, journal))
            if nd and kind == "Retraction":             # these links were all compared by title on 2026-12-30
                c.execute("INSERT OR IGNORE INTO vetted VALUES(?,?)", (nd, tgt))
            n += 1
    f = os.path.join(HERE, "seed", "corrections.csv.gz")       # the same for corrections since July 2025, dated the day they went online
    if os.path.exists(f):
        c.execute("DELETE FROM notices WHERE kind='Correction' AND date>='2025-07-01' AND notice_doi NOT IN (SELECT notice_doi FROM notices WHERE date>'2026-12-28' AND date<=date('now'))")
        with gzip.open(f, "rt", newline="", encoding="utf-8") as fh:
            for nd, tgt, date, journal in csv.reader(fh):
                c.execute("INSERT OR IGNORE INTO notices VALUES(?,?,'Correction',?,?)", (nd, tgt, date, journal))
                n += 1
    kv_set(c, "full_seed", 1)
    c.commit()
    log(f"notices: loaded {n} notices from the full Crossref check")


def _pull_day(c, b, t, day):
    """Every notice of one type indexed on one day, checked against Crossref's own total. Crossref's long
    result lists sometimes drop records without an error, so a short count is asked for again."""
    flt = f"update-type:{t},from-index-date:{day},until-index-date:{day}"
    for attempt in range(4):
        got, off, total = {}, 0, None
        while b.left():
            d = crossref("works", filter=flt, rows="1000", offset=str(off), select=SELECT)
            if not d:
                return False, 0
            total = d["message"].get("total-results", 0)
            if total > 10000:  # a publisher re-filing in bulk: too many for this kind of paging
                return _pull_window(c, b, flt, f"nd_{t}_{day}")
            for it in d["message"].get("items", []):
                got[it["DOI"].lower()] = it
            off += 1000
            if off >= total:
                break
        else:
            return False, 0
        if len(got) >= total:
            n = _store(c, got.values())
            c.commit()
            return True, n
        log(f"notices: {t} {day}: Crossref returned {len(got)} of {total}; asking again")
    n = _store(c, got.values())
    c.commit()
    return True, n


def _pull_window(c, b, flt, key):
    """Page through one filtered window with a cursor; resumable via key."""
    cur = kv_get(c, key, "*")
    got = 0
    while b.left() and cur:
        d = crossref("works", filter=flt, rows="1000", cursor=cur, select=SELECT)
        if not d:
            return False, got
        items = d["message"].get("items", [])
        got += _store(c, items)
        cur = d["message"].get("next-cursor") if items else None
        kv_set(c, key, cur)
    return cur is None, got


def pull_crossref(c, b):
    """First run: every notice, one creation year at a time (Crossref cursors
    are unreliable over very long result sets). Later runs: only notices
    indexed since the previous run."""
    since = kv_get(c, "notices_since")
    this_year = int(today()[:4])
    if since and all(kv_get(c, f"nc_{t}_full") for t in EXTRA_TYPES):
        # Corrections are the bulk of the records, so retractions, withdrawals and removals go first.
        done = kv_get(c, "nd_done") or {}
        finished = True
        order = ["retraction", "withdrawal", "removal", "expression_of_concern"] + [x for x in TYPES if x != "retraction"]
        for t in order + [x for x in EXTRA_TYPES if x not in order]:
            day = datetime.date.fromisoformat(done.get(t) or since)
            tot = 0
            while day <= datetime.date.today():
                ok, got = _pull_day(c, b, t, day.isoformat())
                if not ok:
                    log(f"notices: {t}: +{tot}, stopped at {day}; resuming next run")
                    finished = False  # one type that won't answer must not hold up the others
                    break
                tot += got
                done[t] = day.isoformat()  # today is asked for again tomorrow, since it isn't over yet
                kv_set(c, "nd_done", done)
                day += datetime.timedelta(days=1)
            else:
                log(f"notices: {t}: +{tot}, up to date")
        if finished:
            kv_set(c, "notices_since", today())
        return finished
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
    have = {r[1] for r in c.execute("PRAGMA table_info(rw)")}
    import master
    c.executescript(master.SCHEMA)
    for col in ("publisher", "notice_doi", "orig_date", "country", "authors", "title", "pmid"):
        if col not in have:
            c.execute(f"ALTER TABLE rw ADD COLUMN {col} TEXT")
    if last and kv_get(c, "rw_shape") == 2 and not force and time.time() - time.mktime(time.strptime(last, "%Y-%m-%d")) < 6 * 86400:
        return
    raw = get("https://api.labs.crossref.org/data/retractionwatch", {"mailto": "research@asturiasproject.com"},
              timeout=600, raw=True)
    if not raw:
        log("notices: Retraction Watch download failed")
        return
    rows, bare = [], []
    for r in csv.DictReader(io.StringIO(raw.decode("utf-8", "replace"))):
        r = {k: v or "" for k, v in r.items() if k}     # a download cut off mid-line leaves the last row's fields empty
        doi = norm_doi(r.get("OriginalPaperDOI"))
        pmid = (r.get("OriginalPaperPubMedID") or "").strip().lstrip("0")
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
        if not (doi or "").startswith("10."):    # no DOI on file: kept apart, for the master list
            if r.get("RetractionNature") == "Retraction":
                bare.append((r.get("Record ID"), pmid, norm_doi(r.get("RetractionDOI")), dt, (r.get("Title") or "")[:400], r.get("Journal", "")[:200],
                             (r.get("Publisher") or "")[:200], r.get("Reason", "")[:600]))
            continue
        rows.append((doi, r.get("RetractionNature"), dt, r.get("Reason", "")[:600],
                     r.get("Subject", "")[:300], r.get("Journal", "")[:200], (r.get("Publisher") or "")[:200],
                     norm_doi(r.get("RetractionDOI")), od, (r.get("Country") or "")[:200],
                     (r.get("Author") or "")[:600], (r.get("Title") or "")[:400], pmid))
    # A cut-off or empty download must never replace a good copy: the list only grows, so a shorter one is broken.
    had = c.execute("SELECT COUNT(*) FROM rw").fetchone()[0]
    if len(rows) < 0.97 * had or not rows:
        log(f"notices: Retraction Watch download has {len(rows)} rows, we hold {had}; keeping ours")
        return
    c.execute("DELETE FROM rw")
    c.executemany("INSERT INTO rw(target_doi,nature,date,reasons,subject,journal,publisher,notice_doi,orig_date,"
                  "country,authors,title,pmid) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    c.execute("DELETE FROM rwx")
    c.executemany("INSERT OR REPLACE INTO rwx VALUES(?,?,?,?,?,?,?,?)", bare)
    kv_set(c, "rw_refreshed", today())
    kv_set(c, "rw_shape", 2)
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
    todo = [r[0] for r in c.execute("""SELECT target_doi FROM (SELECT target_doi, date FROM notices UNION ALL SELECT doi, date FROM retracted WHERE doi IS NOT NULL)
        WHERE date >= ? AND date <= date('now', '+1 day') AND target_doi NOT IN (SELECT doi FROM scope)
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
    c.executescript(master.SCHEMA)
    # The first full backlog takes more than one run; each run picks up where the last stopped.
    # Tagging recent papers with a field has its own allowance, ahead of the long backlog, so the
    # all-fields board is never starved by it.
    tag = min(7, minutes * 0.35)
    hush = min(6, minutes * 0.27)
    b = Budget(minutes - tag - hush)
    load_seed(c)
    load_full(c)
    try:
        pull_retraction_watch(c)
    except Exception as e:                 # a bad file there must not stop the rest of the day's work
        c.rollback()
        log(f"notices: Retraction Watch could not be read ({repr(e)[:160]}); keeping ours")
    pull_crossref(c, b)
    try:                                   # papers pulled with no notice, or whose notice nobody linked
        import quiet
        quiet.run(c, Budget(hush))
    except Exception as e:                 # the ordinary counts never wait on this one
        c.rollback()
        log("quiet: stopped early:", repr(e)[:200])
    try:
        master.vet(c, Budget(2), crossref)
        master.build(c)
    except Exception as e:                 # yesterday's list stays
        c.rollback()
        log("master: stopped early:", repr(e)[:200])
    fill_recent_fields(c, Budget(tag))
    classify_unknown_targets(c, b)


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 60)
