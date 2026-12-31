"""One list of every retracted paper, built from three sources, that every figure on the site reads.

  Crossref          publishers' own retraction notices, plus papers marked on their own record
  Retraction Watch  the largest hand-checked list, which runs weeks to months behind
  PubMed            the U.S. National Library of Medicine's list, for medicine and biology

Each paper is counted once. The same paper is recognised across sources by DOI, by PubMed number, or by the DOI of its notice.
Date: Retraction Watch's when it has one, because a person read the notice. Otherwise the earlier of Crossref's and PubMed's:
publishers sometimes file a notice years late. Where Retraction Watch only repeats the paper's own date, that is not used. A paper with no date anywhere is in the total but in no yearly or monthly count.
Papers Retraction Watch lists as reinstated are left out.
"""
import csv
import datetime
import os
import re

from common import log, today

SCHEMA = """
CREATE TABLE IF NOT EXISTS main.retracted(key TEXT PRIMARY KEY, doi TEXT, date TEXT, sources TEXT, title TEXT, journal TEXT,
  publisher TEXT, replaced INTEGER DEFAULT 0) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS main.retracted_date ON retracted(date);
CREATE TABLE IF NOT EXISTS main.pmr(pmid TEXT PRIMARY KEY, doi TEXT, since TEXT, replaced INTEGER DEFAULT 0, tries INTEGER DEFAULT 0,
  skip INTEGER DEFAULT 0) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS main.pmr_doi ON pmr(doi);
CREATE TABLE IF NOT EXISTS main.vetted(notice_doi TEXT, target_doi TEXT, PRIMARY KEY(notice_doi, target_doi)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS main.vet(notice_doi TEXT, target_doi TEXT, title TEXT, n INTEGER, state TEXT DEFAULT 'new', why TEXT, tries INTEGER DEFAULT 0,
  PRIMARY KEY(notice_doi, target_doi)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS main.rwx(rid TEXT PRIMARY KEY, pmid TEXT, notice_doi TEXT, date TEXT, title TEXT, journal TEXT, publisher TEXT, reasons TEXT) WITHOUT ROWID;
"""


NOTICE = re.compile(r"^\W*(retraction (note|notice|statement|and republication|and replacement)\b|statement of retraction|notice of retraction\W*$|"
                    r"(retracted: )?retraction\W*$|editor.?s.? note\W*$|(withdrawal|removal) notice\b|retraction(:|\u2014| of\b))", re.I)


LABEL = re.compile(r"^\W*(retracted|withdrawn|removed)\b\s*(article|chapter|paper|manuscript)?\s*[\]\):.\-\u2013\u2014]+\s*", re.I)
AMENDS = re.compile(r"^\W*((publisher|author)('?s)?\s+)?(retired\s*:|erratum|errata|corrigend\w+|corrections?\s*(to|for|:|\.|$)|((temporary|editorial)\s+)*expression of concern|editor'?s? note\W*$|"
                    r"retraction\s*(note|notice|statement|and re|for|to|of\b|[:.\u2014\[]|$)|(statement|notice) of (retraction|withdrawal|removal)|(withdrawal|removal)\s*(note|notice|statement|for\b|:|\W*$))", re.I)


def junk(doi):
    """DOIs that are never papers: Crossref's own test records, and notices numbered after the paper they retract."""
    return bool(re.match(r"10\.(5555|50505|32013)/", doi or "") or re.search(r"(retraction|erratum|corrigendum)$", doi or ""))


ADMIN = {"Withdrawn as Out of Date", "Notice - Limited or No Information", "Removed", "Temporary Removal", "Date of Article and/or Notice Unknown",
         "Upgrade/Update of Prior Notice(s)", "Retract and Replace", "Notice - Unable to Access via current resources"}


def superseded(reasons):
    """Withdrawn only because a newer version replaced it, as Cochrane does with its reviews. Nothing was wrong, so it isn't a retraction."""
    r = {x.strip().lstrip("+").strip() for x in (reasons or "").split(";") if x.strip()}
    return "Withdrawn as Out of Date" in r and r <= ADMIN


def placeholder(doi, date, orig):
    """Is Retraction Watch's date only the day the paper came out? When a notice carries no date it enters the paper's own. For some
    7,200 conference papers IEEE pulled around 2009-2012 it is the day they went online, weeks after the conference. Counting
    citations "after" such a date would count them all."""
    if not date or not orig:
        return False
    if date <= orig:
        return True
    if not (doi or "").startswith("10.1109/") or date >= "2013":
        return False
    return (datetime.date.fromisoformat(date[:10]) - datetime.date.fromisoformat(orig[:10])).days <= 180


def ticked_every_box(w):
    """One journal filed a paper as corrected, withdrawn, removed and retracted all at once. That says nothing."""
    me = (w.get("DOI") or "").lower()
    kinds = {u.get("type") for u in (w.get("updated-by") or []) + (w.get("update-to") or []) if (u.get("DOI") or "").lower() == me}
    return len(kinds) >= 4 and not re.search(r"retract|withdr|remov", " ".join(w.get("title") or []), re.I)


def not_a_paper(title, types=""):
    """PubMed tags many notices, errata and concerns as retracted publications too: about one in seven of those only it lists.
    1: the title itself is a notice's or an erratum's. 2: only PubMed's type says so. 0: a paper."""
    t = title or ""
    bare = LABEL.sub("", t)
    if AMENDS.match(bare):
        return 1
    if re.search(r"guideline retirement notice", t, re.I):
        return 1
    if re.search(r"\b(committee opinion|practice (bulletin|advisory))\b|ACOG Technology Assessment", t, re.I):
        return 2                                    # medical societies withdraw old guidance when they replace it
    if bare == t and re.search(r"retraction of publication|retraction notice|published erratum|expression.of.concern", types or "", re.I):
        return 2
    return 0


def words(t):
    return set(re.findall(r"\w{4,}", re.sub(r"<[^>]*>", " ", t or "").lower())) - {
        "retracted", "retraction", "article", "notice", "withdrawn", "withdrawal", "note", "with", "from", "statement", "paper", "chapter", "published", "journal"}


def agrees(notice, paper, n=1):
    """Does a notice's title name the paper it is linked to? A notice covering many papers, or titled just "Retraction", can't be
    compared, so it passes. So does a paper whose own title already says it is retracted."""
    a, b = words(notice), words(paper)
    about = r"^\W*(correspondence|comments? on|reply|response to|letter|editorial|commentary|matters arising)\b"
    if re.match(about, paper or "", re.I) and not re.search(about[4:], notice or "", re.I):
        return False                                # a comment on the retracted paper shares its title's words
    if n > 3 or len(a) < 3 or LABEL.match(paper or "") or re.search(r"\bretracted\b", paper or "", re.I):
        return True
    return bool(b) and len(a & b) >= 0.5 * min(len(a), len(b))


def vet(c, b, crossref):
    """No paper counts on one publisher's link alone until the notice's title has been compared with the paper's. Publishers link
    notices to the wrong paper: a rival's, a commentary's, or the next one in the issue. Anything that doesn't agree is held
    back unless Retraction Watch or PubMed lists it."""
    todo = c.execute("SELECT DISTINCT target_doi FROM vet WHERE state='new' AND tries<20").fetchall()
    todo = [d for d, in todo if re.match(r"^10\.\d{4,9}/[^\s,]+$", d)]
    held = 0
    for i in range(0, len(todo), 40):
        if not b.left():
            break
        d = crossref("works", filter=",".join("doi:" + x for x in todo[i:i + 40]), rows="60", select="DOI,title,updated-by")
        if not d or not (d.get("message") or {}).get("items"):
            break
        got = {w["DOI"].lower(): " ".join(w.get("title") or []) for w in d["message"]["items"]}
        for x in todo[i:i + 40]:
            for nd, title, n in c.execute("SELECT notice_doi, title, n FROM vet WHERE target_doi=? AND state='new'", (x,)).fetchall():
                if x not in got:
                    c.execute("UPDATE vet SET tries=tries+1 WHERE notice_doi=? AND target_doi=?", (nd, x))
                    continue
                ok = agrees(title, got[x], n) and not_a_paper(got[x]) != 1
                held += not ok
                c.execute("UPDATE vet SET state=?, why=? WHERE notice_doi=? AND target_doi=?", ("ok" if ok else "held", got[x][:200], nd, x))
        c.commit()
    log(f"master: {len(todo)} new links compared with their papers' titles, {held} held back")


def gather(c):
    """{key: entry}. Pure reading, so it can be tested and compared with what is already stored."""
    end = today()
    ok = lambda d: d if d and "1900" < d <= end else None
    out, bypmid = {}, {}

    def put(key, doi, date, src, title="", journal="", publisher="", replaced=0):
        e = out.setdefault(key, {"doi": doi, "dates": {}, "title": "", "journal": "", "publisher": "", "replaced": 0})
        d = ok(date)
        e["dates"].setdefault(src, None)
        if d and (not e["dates"][src] or d < e["dates"][src]):
            e["dates"][src] = d
        for k, v in (("title", title), ("journal", journal), ("publisher", publisher)):
            e[k] = e[k] or v or ""
        e["replaced"] |= bool(replaced)

    stale = set()
    for doi, date, title, journal, publisher, reasons, pmid, orig in c.execute(
            "SELECT target_doi, date, title, journal, publisher, reasons, pmid, orig_date FROM rw WHERE nature='Retraction'"):
        if superseded(reasons):
            stale.add(doi)
            continue
        put(doi, doi, None if placeholder(doi, date, orig) else date, "RW", title, journal, publisher, "Retract and Replace" in (reasons or ""))
        if pmid:
            bypmid[pmid] = doi
    target = {}
    held = {(n, t) for n, t in c.execute("SELECT notice_doi, target_doi FROM vet WHERE state!='ok'")}     # not compared yet counts as held
    for n, t, date, journal in c.execute("SELECT notice_doi, target_doi, date, journal FROM notices WHERE kind='Retraction'"):
        if (n, t) in held:
            continue
        put(t, t, date, "CR", journal=journal)
        if n != t:
            target.setdefault(n, []).append(t)
    for rid, pmid, nd, date, title, journal, publisher, reasons in c.execute("SELECT rid,pmid,notice_doi,date,title,journal,publisher,reasons FROM rwx"):
        if superseded(reasons):
            continue
        ts = target.get(nd) or []
        key = ts[0] if len(ts) == 1 else "rw:" + rid        # the publisher's notice names the paper Retraction Watch had no DOI for
        if (publisher or "").startswith("IEEE") and (date or "") < "2013":
            date = None                                     # the day the paper went online: see placeholder()
        put(key, key if len(ts) == 1 else None, date, "RW", title, journal, publisher, "Retract and Replace" in (reasons or ""))
        if pmid:
            bypmid[pmid] = key
    for pmid, doi, date, rep, skip in c.execute("SELECT pmid, doi, since, replaced, skip FROM pmr"):
        if skip:                                            # a notice, not a paper: kept only where Retraction Watch says otherwise
            if skip == 1 and doi in out and "RW" not in out[doi]["dates"]:
                out.pop(doi)
            continue
        if (doi or "").startswith("10.1002/14651858.") and doi not in out:
            continue                                        # a Cochrane review replaced by a newer version
        key = doi if doi in out else bypmid.get(pmid) or doi or "pm:" + pmid
        put(key, doi or None, date, "PM", replaced=rep)
    # Some publishers only retitle the paper "RETRACTED: ..." and tell no one. quiet.py finds those and checks the publisher's record.
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='quiet'").fetchone():
        for doi, title, journal, publisher in c.execute("SELECT doi, title, journal, publisher FROM quiet WHERE class='own' AND state IN ('open','noticed')"):
            if doi not in out and not junk(doi) and not_a_paper(title) != 1:
                put(doi, doi, None, "CR", title, journal, publisher)      # when it was retitled is unknown: the day we saw it isn't the day it happened
    # Papers no source links to a notice, found by going through every IEEE title and every Crossref retraction link on 2026-12-31.
    if EXTRA and os.path.exists(EXTRA):
        with open(EXTRA, newline="", encoding="utf-8") as fh:
            for x in csv.DictReader(fh):
                if x["doi"] not in out:
                    put(x["doi"], x["doi"], x["date"] or None, "CR", x["title"], x["journal"], x["publisher"])
    # A record that is itself a notice is not a paper. Titles are on file for recent papers only; older ones were checked by hand.
    for doi, t in c.execute("SELECT doi, title FROM nfield WHERE title!=''").fetchall():
        if doi in out and set(out[doi]["dates"]) == {"CR"} and NOTICE.match(t):
            out.pop(doi)
    for (doi,) in c.execute("""SELECT DISTINCT r.target_doi FROM rw r WHERE r.nature='Reinstatement' AND NOT EXISTS
            (SELECT 1 FROM rw s WHERE s.target_doi=r.target_doi AND s.nature='Retraction' AND s.date>r.date)"""):
        out.pop(doi, None)
    for doi in [k for k in out if junk(k) or (k in stale and "RW" not in out[k]["dates"])]:
        del out[doi]
    # A few publishers title the notice "[Retracted] ..." too. When only Crossref has a record, its title carries that label, and the
    # same publisher has the same title in another record on the list, the labelled one is the notice.
    title = {}
    for doi, t in c.execute("SELECT doi, title FROM nfield WHERE title!='' UNION ALL SELECT doi, title FROM titles WHERE title!=''"):
        if doi in out:
            title.setdefault(doi, t)
    same = {}
    for doi, t in title.items():
        k = re.sub(r"\W|_", "", LABEL.sub("", t).lower())
        if len(k) > 30:
            same.setdefault((doi.split("/")[0], k), []).append(doi)
    for ds in same.values():
        if len(ds) > 1:
            plain = [d for d in ds if not LABEL.match(title[d])]
            for d in ds:
                if plain and LABEL.match(title[d]) and set(out[d]["dates"]) == {"CR"}:
                    del out[d]
    # One retraction on file under two DOIs, or a notice beside its paper: pairs checked on 2026-12-30, and Angewandte Chemie's German and English editions.
    pairs = [(d, "10.1002/anie." + d[13:]) for d in out if d.startswith("10.1002/ange.")]
    f = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seed", "same.csv")
    if os.path.exists(f):
        with open(f, newline="") as fh:
            pairs += [tuple(r) for r in csv.reader(fh) if len(r) == 2]
    for d in [d for d, main in pairs if not main]:          # withdrawn corrigenda, journal tests, retired guidance: read one by one
        out.pop(d, None)
    for other, main in pairs:
        if other.startswith("rw:") and other in out and main and main not in out:
            out[main] = {**out.pop(other), "doi": main}     # Retraction Watch has the paper but not its DOI
        elif other in out and main in out and other != main:
            e = out.pop(other)
            for s, d in e["dates"].items():
                out[main]["dates"][s] = min((x for x in (out[main]["dates"].get(s), d) if x), default=None)
            out[main]["replaced"] |= e["replaced"]
    # Versions of one paper count once: Cochrane updates (.pub2), F1000 (.1, .2) and Research Square (/v1, /v2).
    first = {}
    for doi in sorted(k for k in out if VERSION.match(k)):
        b = VERSION.match(doi)[1]
        if b not in first:
            first[b] = doi
            continue
        a, e = out[first[b]], out.pop(doi)
        for s, d in e["dates"].items():
            a["dates"][s] = min((x for x in (a["dates"].get(s), d) if x), default=None)
        a["replaced"] |= e["replaced"]
    return out


EXTRA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seed", "extra.csv")
VERSION = re.compile(r"^(10\.1002/14651858\.\w+?|10\.12688/\w+\.\d+|10\.21203/[\w.\-]+?)(?:\.pub\d+|\.\d+|/v\d+)?$")


def when(dates):
    return dates.get("RW") or min((d for d in (dates.get("CR"), dates.get("PM")) if d), default=None)


def build(c):
    """Rebuild the list. A source that came back empty would shrink it, so a shorter list never replaces a longer one."""
    c.executescript(SCHEMA)
    new = gather(c)
    had = c.execute("SELECT COUNT(*) FROM retracted").fetchone()[0]
    if len(new) < 0.97 * had:
        log(f"master: {len(new)} papers now, {had} before; keeping the longer list")
        return had
    c.execute("DELETE FROM retracted")
    c.executemany("INSERT INTO retracted VALUES(?,?,?,?,?,?,?,?)",
                  [(k, e["doi"] or (k if k.startswith("10.") else None), when(e["dates"]), "+".join(s for s in ("CR", "RW", "PM") if s in e["dates"]),
                    e["title"], e["journal"], e["publisher"], int(e["replaced"])) for k, e in new.items()])
    c.commit()
    log(f"master: {len(new)} retracted papers")
    return len(new)


# Known answers. If one of these ever comes out wrong, a rule broke or a source changed, and nothing new is published that day.
IN = ("10.1016/s0140-6736(97)11096-0", "10.1126/science.1256151", "10.1038/nature04533", "10.1056/nejmoa2007621", "10.1016/s0140-6736(20)31180-6",
      "10.12694/scpe.v25i6.3345", "10.1109/icccnt61001.2024.10725203", "10.1016/j.jclepro.2019.04.325", "10.1088/1361-6633/ac0a50")
OUT = ("10.1016/s0140-6736(20)30367-6", "10.1016/j.molcel.2024.03.009", "10.1016/j.cemconres.2006.11.019", "10.1016/s0140-6736(18)31484-3",
       "10.1016/s0140-6736(17)31744-0", "10.1002/jtr.2269", "10.1038/ncomms14403")


def problems(c, prev=None):
    """What looks wrong with today's list. Empty means safe to publish. prev: sources() and the 12-month count last published."""
    bad = []
    has = lambda d: c.execute("SELECT 1 FROM retracted WHERE doi=?", (d,)).fetchone()
    bad += [f"{d} is missing, and it is known to be retracted" for d in IN if not has(d)]
    bad += [f"{d} is listed, and it is known not to be retracted" for d in OUT if has(d)]
    s = sources(c)
    if s["total"] < 90000:
        bad.append(f"only {s['total']:,} papers on the list")
    for k, least in (("crossref", 58000), ("retraction_watch", 67000), ("pubmed", 35000)):
        if s[k] < least:
            bad.append(f"{k} supplied only {s[k]:,}")
    if c.execute("SELECT COUNT(*) FROM retracted WHERE date>?", (today(),)).fetchone()[0]:
        bad.append("some retractions are dated in the future")
    day = c.execute("SELECT date, COUNT(*) n FROM retracted WHERE date>date('now','-40 days') GROUP BY 1 ORDER BY n DESC LIMIT 1").fetchone()
    if day and day[1] > 3000:
        bad.append(f"{day[1]:,} retractions on one day, {day[0]}")
    old = (prev or {}).get("sources") or {}
    if old.get("total") and not 0.99 * old["total"] <= s["total"] <= 1.05 * old["total"]:
        bad.append(f"the list went from {old['total']:,} to {s['total']:,}")
    return bad


def sources(c):
    """How many papers each source holds, and how many only it holds."""
    n = dict(c.execute("SELECT sources, COUNT(*) FROM retracted GROUP BY 1"))
    tot = lambda s: sum(v for k, v in n.items() if s in k.split("+"))
    return {"total": sum(n.values()), "undated": c.execute("SELECT COUNT(*) FROM retracted WHERE date IS NULL").fetchone()[0],
            "crossref": tot("CR"), "retraction_watch": tot("RW"), "pubmed": tot("PM"),
            "held_back": c.execute("SELECT COUNT(DISTINCT target_doi) FROM vet WHERE state='held'").fetchone()[0],
            "only": {"crossref": n.get("CR", 0), "retraction_watch": n.get("RW", 0), "pubmed": n.get("PM", 0)}}
