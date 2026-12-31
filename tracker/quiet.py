"""Find retractions and removals that nobody announced properly.

A normal retraction leaves a trail: a separate notice, linked to the paper, that databases pick up. This looks for the
papers where that trail is broken, in four ways:

  unlinked   A notice was published, but the publisher never linked it to the paper. About one notice in ten since 2025.
             The paper named in the notice's title is looked up, and the notice is counted like any other.
  own        The publisher marked the paper RETRACTED on its own record. There is no separate notice, and neither
             Retraction Watch nor PubMed lists it.
  pulled     The same, for papers marked WITHDRAWN or REMOVED.
  silent     Retraction Watch or PubMed lists the paper as retracted, but the publisher's own record still shows nothing.
  preprint   A preprint whose title was replaced with, or prefixed by, "WITHDRAWN".

Every entry is a fact anyone can check in the records named, so no judgment about cause is made or implied. An entry is
listed only after 60 days, so a publisher has time to post a notice, and it comes off the list as soon as one appears.

Sources: Crossref, Retraction Watch, and PubMed's list of retracted papers through Europe PMC.
"""
import csv
import datetime
import difflib
import gzip
import html
import json
import os
import re
import time
import unicodedata

import master

from common import Budget, SITE_DATA, crossref, get, kv_get, kv_set, log, norm_doi, now_iso, openalex, today

HERE = os.path.dirname(os.path.abspath(__file__))
EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
WAIT = 60                                   # days before an entry is listed
CLASSES = ("own", "pulled", "silent", "preprint")
FIELDS = "DOI,title,type,publisher,container-title,issued,created,deposited,update-to,updated-by,volume,issue,page,assertion"
SCHEMA = """
CREATE TABLE IF NOT EXISTS main.quiet(doi TEXT PRIMARY KEY, class TEXT, since TEXT, title TEXT, journal TEXT, publisher TEXT,
  year INTEGER, cites INTEGER, source TEXT, state TEXT DEFAULT 'open', checked TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS main.unlinked(notice_doi TEXT PRIMARY KEY, target_doi TEXT, kind TEXT, date TEXT, title TEXT,
  journal TEXT, publisher TEXT, tries INTEGER DEFAULT 0) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS main.pmtmp(pmid TEXT PRIMARY KEY, doi TEXT, skip INTEGER) WITHOUT ROWID;
"""+master.SCHEMA
RW_ONLY = 21823     # retractions in Crossref that only Retraction Watch entered, never the publisher; counted link by link on 2026-12-30
KINDS = {"retract": "Retraction", "withdraw": "Withdrawal", "remov": "Removal"}
SERIOUS = ("retraction", "partial_retraction", "withdrawal", "removal")
MARK = re.compile(r"^[\W_]*(?:temporary\s+)?(retract|withdraw|remov)(?:ed|al|ion|n)\b(?:\s+(?:article|chapter|paper|publication|preprint))?\s*[\W_]*", re.I)
BARE = re.compile(r"^[\W_]*(withdrawn|retracted|removed)[\W_]*(abstract|article|paper|preprint)?[\W_\d]*$", re.I)
HEAD = re.compile(r"""^[\W_]*(?:(?:editorial|publisher'?s?|expression\s+of)\s+)?(?:(?:notice|statement|note)\s+of\s+)?(?P<k>retract|withdraw|remov)(?:ion|al|ed|n)\b
    (?:\s+(?:note|notice|statement|article|chapter|paper))*(?:\s+and\s+(?:replacement|republication|removal))?(?P<rest>.*)$""", re.I | re.X | re.S)
MARKED = re.compile(r"^[\W_]*(retracted|withdrawn|removed|temporary\s+removal)(?:\s+(?:article|chapter|paper|publication|preprint|manuscript))?\s*(?:[\]\):：.\-–—]|$)", re.I)   # a label, not a word in a sentence
STRICT = re.compile(r"^[\W_]*(?:(?:notice|statement|note)\s+of\s+(?:retraction|withdrawal|removal)\b|(?:retraction|withdrawal|removal)\s+(?:note|notice|statement)\b|(?:article\s+)?(?:retraction|withdrawal)\s*(?:[:\-–—]|$)|retraction\s+(?:of|to)\s*:?\s*[\"“”„«‘'])", re.I)
JOIN = re.compile(r"^[\s\W_]*(?:(?:of|to|for|from|on|regarding|concerning)\b)?[\s\W_]*(?:the\s+)?(?:(?:published\s+)?(?:article|paper|chapter|manuscript)\b)?[\s\W_]*(?:(?:titled|entitled)\b)?[\s\W_]*", re.I)
CITED = [re.compile(r"^.{3,400}?\(\s*(?:19|20)\d\d[a-z]?\s*\)[\s.,:]*(.{15,})$", re.S),       # Smith, A. (2024). Title
         re.compile(r"^(?:[A-Z][\w'’\-]+,\s*(?:[A-Z]\.[\s\-]*)+[;,]?\s*(?:et\s+al\.\s*)?)+(.{15,})$", re.S),  # Smith, A.B. Title
         re.compile(r"^.{2,120}?\bet\s+al\.?[\s,:]*(.{15,})$", re.S | re.I)]                     # Smith et al. Title


# Not quiet, just routine: Cochrane withdraws reviews that are out of date, and medical societies replace old guidance.
ROUTINE = re.compile(r"\b(committee opinion|practice bulletin|publisher['’]?s disclaimer|volume (?:removed|withdrawn))\b", re.I)


_crossref = crossref


def crossref(*a, **k):
    """Crossref's answer, or None. A reply with no list in it counts as no answer, never as "nothing found"."""
    d = _crossref(*a, **k)
    return d if d and isinstance((d.get("message") or {}).get("items"), list) and "total-results" in d["message"] else None


def text(t):
    if isinstance(t, list):
        t = " ".join(t)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", html.unescape(html.unescape(t or "")))).strip()


def loose(t):
    """A title reduced to its letters and digits, so punctuation, accents and markup can't hide a match."""
    t = unicodedata.normalize("NFKD", MARK.sub("", text(t), count=1) if MARK.match(text(t)) and not BARE.match(text(t)) else text(t))
    return re.sub(r"[^\w]|_", "", "".join(ch for ch in t if not unicodedata.combining(ch)).lower())


def read_notice(title):
    """(kind, [possible paper titles], DOI) for a notice's title, or None when it isn't a notice."""
    t = text(title)
    m = HEAD.match(t)
    if not m:
        return None
    kind, rest = KINDS[m["k"].lower()], m["rest"]
    d = re.search(r"10\.\d{4,9}/[^\s\"”»>)\]]+", rest)
    rest = JOIN.sub("", rest, count=1).strip(" \"'“”„«»‘’")
    tries = [rest]
    for r in CITED:
        g = r.match(rest)
        if g:
            tries.append(g.group(1).strip(" \"'“”„«»‘’"))
    q = re.search(r"[“\"«„](.{15,})[”\"»“]", t, re.S)
    if q:
        tries.insert(0, q.group(1).strip())
    return kind, [x for x in dict.fromkeys(tries) if len(loose(x)) >= 15], norm_doi(d.group(0).rstrip(".,;")) if d else None


def same(a, b):
    a, b = loose(a), loose(b)
    if len(a) < 15 or len(b) < 15:
        return False
    if a == b or (min(len(a), len(b)) >= 40 and (a.startswith(b) or b.startswith(a))):
        return True                           # a notice's title may add the journal, volume and page after the paper's
    return min(len(a), len(b)) >= 40 and abs(len(a) - len(b)) < 12 and difflib.SequenceMatcher(None, a, b, False).ratio() >= 0.95


def created(w):
    return ((w.get("created") or {}).get("date-time") or "")[:10]


def year(w):
    try:
        return w["issued"]["date-parts"][0][0]
    except (KeyError, IndexError, TypeError):
        return None


def journal(w):
    return text(w.get("container-title"))[:200]


def target_of(notice, ask=crossref):
    """The paper a notice is about. It must be older than the notice, from the same publisher or journal, and carry the
    same title. Returns (doi, sure): sure is False when Crossref couldn't be asked, so it is tried again."""
    got = read_notice(notice.get("title"))
    me = norm_doi(notice["DOI"])
    if not got:
        return None, True
    kind, titles, doi = got
    if doi and doi != me:
        return doi, True
    for t in titles[:3]:
        d = ask("works", **{"query.bibliographic": t[:300], "rows": "8", "select": FIELDS})
        if d is None:
            return None, False
        hits = []
        for w in d["message"].get("items", []):
            x = norm_doi(w["DOI"])
            wt = text(w.get("title"))
            head = HEAD.match(wt)
            if x == me or not same(t, wt) or created(w) > created(notice):
                continue
            if head and not re.match(r"^[\W_]*(retracted|withdrawn|removed)\b", wt, re.I):
                continue                       # another notice about the same paper
            near = (bool(journal(w)) and journal(w).lower() == journal(notice).lower(), w.get("publisher") == notice.get("publisher"), x.split("/")[0] == me.split("/")[0])
            if any(near):
                hits.append((loose(t) == loose(wt), sum(near), w.get("type") != "posted-content", len(loose(wt)), -int(created(w).replace("-", "") or 0), x))
        if hits:
            return max(hits)[-1], True
    return None, True


def linked(w):
    """Notices on this paper's record that are separate documents. Elsevier files many retraction notices as errata, so any
    linked correction counts: better to miss a quiet case than to call an announced one quiet."""
    me = norm_doi(w["DOI"])
    return [u for u in w.get("updated-by") or [] if norm_doi(u.get("DOI")) != me and u.get("type") not in ("new_version", "new_edition", "addendum", "clarification", "expression_of_concern")]


def judge(w, listed):
    """Which kind of quiet case is this record, if any? listed: names of the outside lists that hold the paper."""
    t, me = text(w.get("title")), norm_doi(w["DOI"])
    if linked(w) or w.get("type") not in ("journal-article", "proceedings-article", "book-chapter", "posted-content", None):
        return None
    if any(re.search(r"see the retraction notice|retraction note (to )?this article", str(a.get("value") or ""), re.I) for a in w.get("assertion") or []):
        return None                            # the record names a notice in words, though nothing links to it
    if master.not_a_paper(t) == 1 or master.junk(me) or master.ticked_every_box(w):
        return None
    if w.get("type") == "book-chapter" and me.startswith(("10.1515/", "10.1524/")):
        return None                            # De Gruyter relabels tables of contents and whole re-registered books this way
    if me.startswith("10.1002/14651858.") or ROUTINE.search(t):
        return None
    if BARE.match(t):
        return "preprint" if w.get("type") == "posted-content" else None      # a pulled meeting abstract is routine
    m = MARKED.match(t)
    own = {u.get("type") for u in w.get("updated-by") or [] if norm_doi(u.get("DOI")) == me and u.get("source") != "retraction-watch"}
    if w.get("type") == "posted-content":
        return "preprint" if m or own & set(SERIOUS) else None
    if m or own & set(SERIOUS):
        if HEAD.match(t) and not m:
            return None                        # the record is itself a notice
        if listed:
            return None                        # known elsewhere: not quiet
        word = (m.group(1).lower() if m else "")
        return "own" if word == "retracted" or (not word and "retraction" in own) else "pulled"
    if HEAD.match(t) or re.match(r"^[\W_]*(expression of concern|erratum|corrigendum|correction|editorial note)\b", t, re.I) or any(norm_doi(u.get("DOI")) != me for u in w.get("update-to") or []):
        return None                            # the record is a notice about some other paper
    return "silent" if listed else None


# ---------------------------------------------------------------- daily work

def by_doi(dois):
    """Crossref's records for up to 40 papers in one request. None when it couldn't be asked."""
    ok = [d for d in dois if "," not in d and re.match(r"^10\.\d{4,9}/\S+$", d)]
    if not ok:
        return {}
    d = crossref("works", filter=",".join("doi:" + x for x in ok), rows="60", select=FIELDS)
    return None if d is None else {norm_doi(w["DOI"]): w for w in d["message"].get("items", [])}


def add(c, doi, cls, w, source, since=None):
    c.execute("""INSERT INTO quiet(doi,class,since,title,journal,publisher,year,cites,source,state,checked) VALUES(?,?,?,?,?,?,?,NULL,?,'open',?)
        ON CONFLICT(doi) DO UPDATE SET class=excluded.class, title=excluded.title, source=excluded.source, state='open', checked=excluded.checked""",
              (doi, cls, since, re.sub(r"^[\W_]*(retracted|withdrawn|removed|temporary removal)(\s+(article|chapter|paper))?[\W_]*", "", text(w.get("title")), flags=re.I)[:400] or text(w.get("title"))[:400],
               journal(w), text(w.get("publisher"))[:200], year(w), source, today()))


def outside(c, doi):
    out = []
    if c.execute("SELECT 1 FROM rw WHERE target_doi=? AND nature='Retraction' LIMIT 1", (doi,)).fetchone():
        out.append("Retraction Watch")
    if c.execute("SELECT 1 FROM pmr WHERE doi=? AND skip=0", (doi,)).fetchone():
        out.append("PubMed")
    return out


def seeds(c):
    """One-off: the backlog worked out on 2026-12-30, so the page is complete from the first run."""
    if kv_get(c, "quiet_seed") == 1:
        return
    f = os.path.join(HERE, "seed", "quiet.csv.gz")
    if os.path.exists(f):
        with gzip.open(f, "rt", newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                c.execute("INSERT OR IGNORE INTO quiet VALUES(?,?,?,?,?,?,?,?,?,?,?)", (r["doi"], r["class"], r["since"], r["title"], r["journal"],
                          r["publisher"], int(r["year"] or 0) or None, int(r["cites"]) if r["cites"] else None, r["source"], r.get("state") or "open", "2026-12-30"))
    f = os.path.join(HERE, "seed", "unlinked.csv.gz")
    if os.path.exists(f):
        with gzip.open(f, "rt", newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                c.execute("INSERT OR IGNORE INTO unlinked VALUES(?,?,?,?,?,?,?,1)", (r["notice"], r["target"] or None, r["kind"], r["date"], r["title"], r["journal"], r["publisher"]))
                if r["target"]:
                    c.execute("INSERT OR IGNORE INTO notices VALUES(?,?,?,?,?)", (r["notice"], r["target"], r["kind"], r["date"], r["journal"]))
        kv_set(c, "quiet_from", "2026-12-20")
        first = c.execute("SELECT MIN(date) FROM unlinked WHERE date>'2015'").fetchone()[0]
        if first:
            kv_set(c, "quiet_back", first[:7])      # older months are filled in from here, backwards
    f = os.path.join(HERE, "seed", "pubmed.csv.gz")     # refreshed from PubMed itself every week
    if os.path.exists(f):
        with gzip.open(f, "rt", newline="") as fh:
            c.executemany("INSERT OR IGNORE INTO pmr(pmid,doi,since,replaced,skip) VALUES(?,?,?,?,?)",
                          [(r["pmid"], r["doi"] or None, r["date"] or None, int(r["replaced"]), int(r["skip"])) for r in csv.DictReader(fh)])
    kv_set(c, "quiet_seed", 1)
    log("quiet: loaded the backlog")


def titled(first, last, field="created", kinds=("retraction", "retracted", "withdrawn", "withdrawal", "removal", "removed")):
    """Every record whose title carries one of these words, created (or re-filed) in this window. None if any request fails."""
    out = {}
    for word in kinds:
        off = 0
        while True:
            d = crossref("works", **{"query.title": word, "filter": f"from-{field}-date:{first},until-{field}-date:{last}", "rows": "1000", "offset": str(off), "select": FIELDS})
            if d is None:
                return None
            it = d["message"]["items"]
            if not it and off < d["message"]["total-results"]:
                return None                     # it stopped partway; try the whole week again next time
            for w in it:
                if HEAD.match(text(w.get("title"))) or MARK.match(text(w.get("title"))):
                    out[norm_doi(w["DOI"])] = w
            off += 1000
            if off >= min(d["message"].get("total-results", 0), 9000):
                break
    return out


def is_paper(c, doi, w):
    """A record that is plainly the retracted paper itself, so there is no other paper to look up."""
    t = text(w.get("title"))
    if not STRICT.match(t) and not (MARKED.match(t) and created(w) >= (datetime.date.today() - datetime.timedelta(days=45)).isoformat()):
        return True                             # "Removal of dyes from water", or an old paper re-filed with RETRACTED in its title
    return bool(w.get("type") == "posted-content" or any(norm_doi(u.get("DOI")) == doi for u in w.get("updated-by") or [])
                or MARKED.match(text(w.get("title"))) and (w.get("publisher") or "").startswith("Elsevier") or outside(c, doi))


def new_records(c, b):
    """Notices nobody linked, papers born or re-filed under a RETRACTED title, and withdrawn preprints, since the last run."""
    last = datetime.date.fromisoformat(kv_get(c, "quiet_from") or (datetime.date.today() - datetime.timedelta(days=30)).isoformat())
    n = {"matched": 0, "unmatched": 0, "marked": 0}
    end = datetime.date.today()
    while last <= end and b.left():
        stop = min(last + datetime.timedelta(days=1), end)
        got = {}
        for field in ("created", "deposit"):    # Crossref's name for "re-filed" is deposit
            g = titled(last, stop, field)
            if g is None:
                log("quiet: Crossref stopped answering; resuming tomorrow")
                return n
            got.update(g)
        for doi, w in got.items():
            if not b.left():
                return n
            if w.get("update-to") and any(norm_doi(u.get("DOI")) != doi for u in w["update-to"]):
                continue                        # a properly linked notice: notices.py has it
            if c.execute("SELECT 1 FROM unlinked WHERE notice_doi=? AND (target_doi IS NOT NULL OR tries>=3)", (doi,)).fetchone():
                continue
            if c.execute("SELECT 1 FROM quiet WHERE doi=? AND class NOT IN ('other','absent')", (doi,)).fetchone():
                continue
            tgt, sure = (None, True) if is_paper(c, doi, w) else target_of(w)
            if not sure:
                continue
            if tgt:
                keep(c, doi, tgt, w)
                n["matched"] += 1
                continue
            cls = judge(w, outside(c, doi))
            if cls:
                if not c.execute("SELECT 1 FROM quiet WHERE doi=?", (doi,)).fetchone():
                    add(c, doi, cls, w, "Crossref", today())
                    n["marked"] += 1
            elif STRICT.match(text(w.get("title"))) and w.get("type") != "posted-content":
                keep(c, doi, None, w)
                n["unmatched"] += 1
        c.commit()
        last = stop + datetime.timedelta(days=1)
        kv_set(c, "quiet_from", min(last, end - datetime.timedelta(days=2)).isoformat())
    return n


def backfill(c, b, floor="2015-01"):
    """Notices that were never linked, one older month at a time, whenever a run has time to spare."""
    n = 0
    while b.left():
        y, m = map(int, (kv_get(c, "quiet_back") or today()[:7]).split("-"))
        m, y = (m - 1, y) if m > 1 else (12, y - 1)
        if f"{y:04d}-{m:02d}" < floor:
            break
        last = (datetime.date(y + m // 12, m % 12 + 1, 1) - datetime.timedelta(days=1)).isoformat()
        got = titled(f"{y:04d}-{m:02d}-01", last, "created", ("retraction", "retracted"))
        if got is None:
            break
        for doi, w in got.items():
            if not b.left():
                return n                       # the month is done again next time; what was found is kept
            if w.get("type") == "posted-content" or not STRICT.match(text(w.get("title"))) or any(norm_doi(u.get("DOI")) != doi for u in w.get("update-to") or []) \
                    or c.execute("SELECT 1 FROM unlinked WHERE notice_doi=?", (doi,)).fetchone():
                continue
            tgt, sure = target_of(w)
            if sure:
                keep(c, doi, tgt, w)
                n += bool(tgt)
        c.commit()
        kv_set(c, "quiet_back", f"{y:04d}-{m:02d}")
    return n


def keep(c, doi, tgt, w):
    kind = read_notice(w.get("title"))[0]
    c.execute("INSERT OR REPLACE INTO unlinked VALUES(?,?,?,?,?,?,?,COALESCE((SELECT tries FROM unlinked WHERE notice_doi=?),0)+1)",
              (doi, tgt, kind, created(w), text(w.get("title"))[:400], journal(w), text(w.get("publisher"))[:200], doi))
    if tgt:
        c.execute("INSERT OR IGNORE INTO notices VALUES(?,?,?,?,?)", (doi, tgt, kind, created(w), journal(w)))
        c.execute("UPDATE quiet SET state='noticed', checked=? WHERE doi=? AND class!='silent'", (today(), tgt))


def pubmed(c, b):
    """PubMed's whole list of retracted papers, once a week, with the date of each paper's retraction notice.
    A short or broken download never replaces a good one, and a paper PubMed drops from its list is dropped here too."""
    last = kv_get(c, "pm_day")
    if not last or (datetime.date.today() - datetime.date.fromisoformat(last)).days >= 7:
        at = kv_get(c, "pm_at") or {}
        if not at or (datetime.date.today() - datetime.date.fromisoformat(at["on"])).days > 3:
            c.execute("DELETE FROM pmtmp")
            at = {"on": today(), "cur": "*"}
        want = at.get("want")
        while at["cur"] and b.left():               # a slow day picks up here tomorrow instead of starting over
            d = get(EPMC, {"query": 'PUB_TYPE:"Retracted Publication" AND SRC:MED', "format": "json", "resultType": "lite",
                    "pageSize": "1000", "cursorMark": at["cur"]}, timeout=120, tries=3)
            if not d or "hitCount" not in d:
                break
            want = at["want"] = d["hitCount"]
            it = (d.get("resultList") or {}).get("result") or []
            c.executemany("INSERT OR REPLACE INTO pmtmp VALUES(?,?,?)", [(str(x.get("pmid") or x["id"]), norm_doi(x.get("doi")), master.not_a_paper(x.get("title"), x.get("pubType")))
                                                                        for x in it if x.get("pmid") or x.get("id")])
            nxt = d.get("nextCursorMark")
            at["cur"] = nxt if it and nxt != at["cur"] else None
            kv_set(c, "pm_at", at)
            c.commit()
        rows = c.execute("SELECT pmid, doi, skip FROM pmtmp").fetchall()
        had = c.execute("SELECT COUNT(*) FROM pmr").fetchone()[0]
        if at["cur"]:
            log(f"quiet: PubMed list is {len(rows)} of {want} so far; carrying on next run and keeping ours")
        elif not want or len(rows) < 0.97 * want or len(rows) < 0.97 * had:
            log(f"quiet: PubMed list came back short ({len(rows)} of {want}); keeping ours")
            kv_set(c, "pm_at", None)
        else:
            c.executemany("INSERT INTO pmr(pmid,doi,skip) VALUES(?,?,?) ON CONFLICT(pmid) DO UPDATE SET doi=excluded.doi, skip=excluded.skip", rows)
            c.execute("DELETE FROM pmr WHERE pmid NOT IN (SELECT pmid FROM pmtmp)")
            kv_set(c, "pm_day", today())
            kv_set(c, "pm_at", None)
            c.commit()
            log(f"quiet: PubMed lists {len(rows)} retracted papers")
    dates(c, b)


def by_id(ids):
    """{PubMed id: full record} for up to 80 ids, or None if PubMed didn't answer."""
    d = get(EPMC, {"query": "SRC:MED AND (" + " OR ".join("EXT_ID:" + i for i in ids) + ")", "format": "json", "resultType": "core", "pageSize": "100"}, timeout=120, tries=3)
    it = ((d or {}).get("resultList") or {}).get("result")
    return {str(x.get("pmid") or x.get("id")): x for x in it} if it else None


def dates(c, b):
    """When each paper was retracted, by PubMed: follow the paper's own link to its notice and take the notice's date.
    (Searching for notices by type misses a third of them: PubMed renamed the type in 2025.)"""
    todo = [r[0] for r in c.execute("SELECT pmid FROM pmr WHERE since IS NULL AND tries<4 ORDER BY tries, CAST(pmid AS INTEGER) DESC LIMIT 2000")]
    for i in range(0, len(todo), 80):
        if not b.left():
            break
        chunk = [p for p in todo[i:i + 80] if p.isdigit()]
        got = by_id(chunk) if chunk else None
        if got is None:
            break
        links, rep = {}, set()
        for p, x in got.items():
            for q in (x.get("commentCorrectionList") or {}).get("commentCorrection") or []:
                t = (q.get("type") or "").lower()
                if t.startswith("retraction in") and str(q.get("id") or "").isdigit():
                    links.setdefault(p, []).append(str(q["id"]))
                if "republished" in t:
                    rep.add(p)
        ids, seen = sorted({n for v in links.values() for n in v}), {}
        for k in range(0, len(ids), 80):
            r = by_id(ids[k:k + 80])
            if r is None:
                return
            seen.update(r)
        for p in chunk:
            ds = [min(d, today()) for n in links.get(p, []) if (d := (seen.get(n) or {}).get("firstPublicationDate"))]
            c.execute("UPDATE pmr SET since=?, replaced=?, tries=tries+1 WHERE pmid=?", (min(ds, default=None), int(p in rep), p))
        c.commit()


def suspects(c, b, limit=4000):
    """New papers to look at: marked on their own record only, or listed outside and absent from Crossref's notices.
    Then the open list itself, oldest check first, so an entry comes off once a notice is posted."""
    new = [r[0] for r in c.execute("""SELECT DISTINCT target_doi FROM notices n WHERE notice_doi=target_doi AND kind IN ('Retraction','Withdrawal','Removal','Partial retraction')
        AND NOT EXISTS (SELECT 1 FROM notices m WHERE m.target_doi=n.target_doi AND m.notice_doi!=n.target_doi AND m.kind IN ('Retraction','Withdrawal','Removal','Partial retraction'))
        AND target_doi NOT IN (SELECT doi FROM quiet) AND target_doi NOT IN (SELECT target_doi FROM rw) AND target_doi NOT IN (SELECT doi FROM pmr WHERE doi IS NOT NULL AND skip=0) LIMIT ?""", (limit,))]
    new += [r[0] for r in c.execute("""SELECT doi FROM (SELECT DISTINCT target_doi doi FROM rw WHERE nature='Retraction' UNION SELECT doi FROM pmr WHERE doi IS NOT NULL AND skip=0)
        WHERE doi NOT IN (SELECT target_doi FROM notices WHERE kind IN ('Retraction','Withdrawal','Removal','Partial retraction')
          AND notice_doi NOT IN (SELECT notice_doi FROM unlinked)) AND doi NOT IN (SELECT doi FROM quiet) LIMIT ?""", (limit,))]
    old = [r[0] for r in c.execute("SELECT doi FROM quiet WHERE state='open' AND checked<? ORDER BY checked LIMIT ?",
                                   ((datetime.date.today() - datetime.timedelta(days=14)).isoformat(), limit))]
    n = {"checked": 0, "added": 0, "cleared": 0}
    ready = c.execute("SELECT EXISTS(SELECT 1 FROM pmr) AND EXISTS(SELECT 1 FROM rw)").fetchone()[0]   # both outside lists are on file
    todo = list(dict.fromkeys(new + old))
    for i in range(0, len(todo), 40):
        if not b.left():
            break
        chunk = todo[i:i + 40]
        got = by_doi(chunk)
        if got is None:
            break
        for doi in chunk:
            w, known = got.get(doi), c.execute("SELECT state FROM quiet WHERE doi=?", (doi,)).fetchone()
            n["checked"] += 1
            if not w:                           # not a Crossref DOI, or missing: the wide watch follows missing ones
                c.execute("INSERT OR IGNORE INTO quiet(doi,class,since,state,checked) VALUES(?,'absent',?,'set aside',?)", (doi, today(), today()))
                c.execute("UPDATE quiet SET checked=? WHERE doi=?", (today(), doi))
                continue
            lists = outside(c, doi)
            cls = judge(w, lists)
            if cls:
                if known:
                    c.execute("UPDATE quiet SET class=?, checked=? WHERE doi=?", (cls, today(), doi))
                else:
                    since = c.execute("SELECT MIN(d) FROM (SELECT date d FROM notices WHERE target_doi=? UNION ALL SELECT date FROM rw WHERE target_doi=? UNION ALL SELECT since FROM pmr WHERE doi=?)", (doi, doi, doi)).fetchone()[0]
                    add(c, doi, cls, w, " and ".join(lists) or "Crossref", since)
                    n["added"] += 1
            elif not ready and not linked(w):
                continue                        # can't tell yet, so nothing is cleared or set aside
            else:
                state = "noticed" if linked(w) else "set aside"
                c.execute("INSERT OR IGNORE INTO quiet(doi,class,since,state,checked) VALUES(?,'other',?,?,?)", (doi, today(), state, today()))
                if known and known[0] == "open":
                    n["cleared"] += 1
                c.execute("UPDATE quiet SET state=?, checked=? WHERE doi=?", (state, today(), doi))
        c.commit()
    return n


def citations(c, b, limit=3000):
    todo = [r[0] for r in c.execute("SELECT doi FROM quiet WHERE state='open' AND cites IS NULL LIMIT ?", (limit,))]
    todo = [d for d in todo if re.match(r"^10\.\d{4,9}/[^\s|,]+$", d)]
    for i in range(0, len(todo), 50):
        if not b.left():
            break
        d = openalex("works", filter="doi:" + "|".join(todo[i:i + 50]), select="doi,cited_by_count", **{"per-page": "50"})
        if not d or not d.get("results"):
            break
        got = {norm_doi(w["doi"]): w.get("cited_by_count") or 0 for w in d.get("results", [])}
        c.executemany("UPDATE quiet SET cites=? WHERE doi=?", [(got.get(x, 0), x) for x in todo[i:i + 50]])
        c.commit()


def part(b, share):
    return Budget(max(0.0, (b.end - time.time()) / 60 * share))


def run(c, b):
    c.executescript(SCHEMA)
    seeds(c)
    pubmed(c, b)
    a = new_records(c, part(b, 0.55))      # a busy week must not use up the time for checking the list itself
    s = suspects(c, b)
    citations(c, b)
    old = backfill(c, b)
    log(f"quiet: notices matched to their papers {a['matched']}, not matched {a['unmatched']}, older ones {old}; newly marked records {a['marked']}; "
        f"{s['checked']} records checked, {s['added']} added, {s['cleared']} cleared")


# ---------------------------------------------------------------- what the site reads

def publish(c, out=None):
    c.executescript(SCHEMA)
    if not kv_get(c, "quiet_seed"):
        return None
    f = os.path.join(HERE, "seed", "notquiet.txt")          # in Retraction Watch after all, with no DOI or a different one: matched by title on 2026-12-31
    if os.path.exists(f):
        c.executemany("UPDATE quiet SET state='set aside' WHERE doi=?", [(x.strip(),) for x in open(f)])
        c.commit()
    cut = (datetime.date.today() - datetime.timedelta(days=WAIT)).isoformat()
    on = "state='open' AND (since IS NULL OR since<=?)"
    q = lambda sql, *a: c.execute(sql, a).fetchall()
    row = lambda r: {"doi": r[0], "title": r[1], "journal": r[2], "publisher": r[3], "year": r[4], "cites": r[5] or 0, "source": r[6], "class": r[7]}
    cols = "doi,title,journal,publisher,year,cites,source,class"
    d = {"updated": now_iso(), "wait_days": WAIT, "classes": {}, "waiting": q("SELECT COUNT(*) FROM quiet WHERE state='open' AND since>?", cut)[0][0]}
    for k in CLASSES:
        n, cites = q(f"SELECT COUNT(*), SUM(cites) FROM quiet WHERE class=? AND {on}", k, cut)[0]
        d["classes"][k] = {
            "n": n, "cites": cites or 0,
            "by_year": q(f"SELECT year, COUNT(*) FROM quiet WHERE class=? AND {on} AND year>=2000 GROUP BY year ORDER BY year", k, cut),
            "publishers": q(f"SELECT publisher, COUNT(*) FROM quiet WHERE class=? AND {on} GROUP BY publisher ORDER BY 2 DESC LIMIT 8", k, cut),
            "top": [row(r) for r in q(f"SELECT {cols} FROM quiet WHERE class=? AND {on} AND title!='' ORDER BY cites DESC, doi LIMIT 60", k, cut)] if k != "preprint" else []}
    yr = (datetime.date.today() - datetime.timedelta(days=365)).isoformat()
    m, u = q("SELECT SUM(target_doi IS NOT NULL), SUM(target_doi IS NULL) FROM unlinked WHERE date>=?", yr)[0]
    d["unlinked"] = {"matched_year": m or 0, "unmatched_year": u or 0,
                     "publishers": q("SELECT publisher, COUNT(*) FROM unlinked WHERE date>=? GROUP BY publisher ORDER BY 2 DESC LIMIT 8", yr)}
    d["rw_only"] = RW_ONLY
    d["cleared"] = q("SELECT COUNT(*) FROM quiet WHERE state='noticed' AND class!='other'")[0][0]
    if not sum(v["n"] for v in d["classes"].values()):
        return None
    out = out or os.path.join(SITE_DATA, "quiet.json")
    with open(out + ".tmp", "w") as f:
        json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(out + ".tmp", out)
    return d
