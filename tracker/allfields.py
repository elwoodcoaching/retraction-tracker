"""Why papers are retracted, who keeps citing them, who published and paid for them: in every field of research.

Writes data/integrity/all-fields.json once a week. Retractions, reasons and publishers come from the Retraction Watch
database; citations, authors and funders come from OpenAlex. Any lookup that fails leaves the last published file alone.

  python allfields.py [minutes]
"""
import collections
import concurrent.futures as cf
import csv
import datetime
import io
import itertools
import json
import os
import statistics
import sys

import common
import federal_rates
import insights
import master
from common import Budget, get, log, norm_doi, now_iso, openalex, reason_group

OUT = os.path.join(common.SITE_DATA, "all-fields.json")
csv.field_size_limit(10 ** 9)
OTHER = "other or not stated"
GROUPS = [g for g, _ in common.RW_GROUPS] + ["objections or complaints", OTHER]
US = "type:article,has_doi:true,publication_year:2005-2025,authorships.countries:US"
WORKERS = int(os.environ.get("AF_WORKERS", "6"))

# Retraction notices that publishers filed as errata, by year, counted title by title on 2026-12-30.
MISFILED = {"2005": 6, "2006": 9, "2007": 10, "2008": 12, "2009": 17, "2010": 31, "2011": 32, "2012": 56, "2013": 112, "2014": 128, "2015": 162, "2016": 147, "2017": 116, "2018": 316, "2019": 203, "2020": 372, "2021": 344, "2022": 619, "2023": 696, "2024": 809, "2025": 1662, "2026": 2679}

# What a notice has to say outright before a paper is listed under fraud or misrepresentation.
DECEIT = {"Falsification/Fabrication of Data": "Made-up or falsified data", "Falsification/Fabrication of Results": "Made-up or falsified results",
          "Falsification/Fabrication of Image": "Made-up or falsified images", "Misconduct by Author": "Misconduct by an author",
          "Misconduct - Official Investigation(s) and/or Finding(s)": "Misconduct found by an official inquiry",
          "False/Forged Authorship": "Forged authorship", "False/Forged Affiliation": "Forged affiliation",
          "Sabotage of Materials": "Sabotaged materials", "Hoax Paper": "Hoax paper", "Paper Mill": "Paper mill"}
# "Manipulation" stays out of that list: notices filed under it often only raise concerns about an image.
PLAIN = [("Manipulation of Images", "Suspected image manipulation"), ("Manipulation of", "Suspected data manipulation"), ("Compromised Peer Review", "Compromised peer review"), ("Rogue Editor", "Compromised peer review"),
         ("Computer-Aided Content or Computer-Generated Content", "Computer-generated content"),
         ("Duplication of/in Image", "Duplicated images"), ("Plagiarism", "Plagiarism"), ("Euphemisms for Plagiarism", "Overlap with others' work"),
         ("Duplication of", "Duplicate publication"), ("Euphemisms for Duplication", "Overlap with the authors' own work"),
         ("Unreliable Data", "Unreliable data"), ("Original Data and/or Images not Provided", "Original data not provided"),
         ("Results Not Reproducible", "Results couldn't be reproduced"), ("Error in", "Error in the paper"),
         ("Lack of IRB", "Ethics approval problems"), ("Informed/Patient Consent", "Patient consent problems"), ("Concerns/Issues about Data", "Concerns about the data"),
         ("Concerns/Issues about Image", "Concerns about images"), ("Concerns/Issues about Peer Review", "Concerns about peer review"),
         ("Unreliable Results", "Unreliable results"), ("Concerns/Issues about Authorship", "Authorship concerns"),
         ("Concerns/Issues about Referencing", "Citation problems"), ("Error by Journal", "Publisher's error"),
         ("Lack of Approval", "Published without approval"), ("Conflict of Interest", "Undisclosed conflict of interest"),
         ("Limited or No Information", "Notice gives no reason")]


def codes(reasons):
    return [x.strip().lstrip("+") for x in (reasons or "").split(";") if x.strip()]


def plain(reasons):
    """The reason in a few plain words, and whether the notice itself describes deceit."""
    cs = codes(reasons)
    for c in cs:
        if c in DECEIT:
            # the most specific charge first; "paper mill" only when nothing sharper is on record
            best = next((DECEIT[x] for x in DECEIT if x in cs), DECEIT[c])
            return best, True
    for key, words in PLAIN:
        if any(c.startswith(key) for c in cs):
            return words, False
    return None, False


def iso(us):
    try:
        m, d, y = us.split(" ")[0].split("/")
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    except Exception:
        return None


def load(path=None):
    if path:
        raw = open(path, "rb").read()
    else:
        raw = get("https://api.labs.crossref.org/data/retractionwatch", {"mailto": common.MAILTO}, timeout=900, raw=True)
    if not raw or len(raw) < 30_000_000:
        return None
    out = []
    for r in csv.DictReader(io.StringIO(raw.decode("utf-8", "replace"))):
        out.append(dict(doi=norm_doi(r.get("OriginalPaperDOI")), nature=r.get("RetractionNature"), date=iso(r.get("RetractionDate") or ""),
                        orig=iso(r.get("OriginalPaperDate") or ""), reasons=r.get("Reason") or "", publisher=r.get("Publisher") or "",
                        title=r.get("Title") or "", journal=r.get("Journal") or "", rid=r.get("Record ID")))
    return out if len(out) > 70_000 else None


def in_pages(flt, select, years=None):
    """Every result of one query, or None if any page failed. Page numbers stop at 10,000 results, so bigger ones are asked year by year."""
    if years is None:
        d = openalex("works", filter=flt, select=select, page="1", **{"per-page": "200"})
        if not d:
            return None
        if d["meta"]["count"] > 10_000:
            out = []
            this = int(common.today()[:4])
            for y in range(1900, this + 2):
                if y > 1900 and y < 2005:
                    continue
                r = in_pages(flt + (",publication_year:<2005" if y == 1900 else f",publication_year:{y}"), select, True)
                if r is None:
                    return None
                out += r
            return out
    else:
        d = openalex("works", filter=flt, select=select, page="1", **{"per-page": "200"})
        if not d or d["meta"]["count"] > 10_000:
            return None
    out = list(d["results"])
    for pg in range(2, (d["meta"]["count"] + 199) // 200 + 1):
        x = openalex("works", filter=flt, select=select, page=str(pg), **{"per-page": "200"})
        if not x:
            return None
        out += x["results"]
    return out


def notice_years(ret, eoc):
    """Notices by year: retractions from the master list, concerns from Retraction Watch, corrections from Crossref's own counts
    less the retraction notices filed as errata. The page uses this up to 2022 and monthly counts from 2023."""
    out = {str(y): {"year": str(y), "Correction": 0, "Retraction": 0, "Expression of concern": 0} for y in range(2005, int(common.today()[:4]) + 1)}
    for kind in ("correction", "erratum", "corrigendum"):
        d = common.crossref("works", filter=f"update-type:{kind}", rows="0", facet="published:*")
        years = ((((d or {}).get("message") or {}).get("facets") or {}).get("published") or {}).get("values")
        if not years:
            raise RuntimeError("the correction counts could not be read")
        for y, n in years.items():
            if str(y) in out:
                out[str(y)]["Correction"] += n
    for y, k in MISFILED.items():
        out[y]["Correction"] = max(0, out[y]["Correction"] - k)
    for ds, name in (([r["date"] for r in ret.values() if r["date"]], "Retraction"), (eoc.values(), "Expression of concern")):
        for d in ds:
            if d[:4] in out:
                out[d[:4]][name] += 1
    return [out[y] for y in sorted(out)]


def every(ex, fn, jobs, b):
    out = []
    for i in range(0, len(jobs), WORKERS * 8):
        if not b.left(60):
            raise TimeoutError("ran out of time")
        for r in ex.map(fn, jobs[i:i + WORKERS * 8]):
            if r is None:
                raise RuntimeError("a lookup failed")
            out.append(r)
    return out


def most_cited(ret, works, n=10):
    """The papers the site names as most cited. Each must be on two of the three lists, dated, and not a retract-and-replace."""
    ok = (d for d in works if ret[d]["two"] and ret[d]["date"] and "Retract and Replace" not in ret[d]["reasons"])
    return sorted(ok, key=lambda d: -works[d]["cited_by_count"])[:n]


def compute(rows, b, full):
    today = common.today()
    ret = {}
    for r in rows:
        if r["nature"] != "Retraction" or not r["date"] or r["date"] > today or master.superseded(r["reasons"]):
            continue
        k = r["doi"] if r["doi"] and r["doi"].startswith("10.") else "rw:" + r["rid"]
        if k not in ret or r["date"] < ret[k]["date"]:
            ret[k] = dict(r, reasons=";".join(filter(None, [r["reasons"], (ret.get(k) or {}).get("reasons")])))
    # Reasons and publishers' records come from Retraction Watch alone. Everything else counts every retracted paper on the
    # master list: Crossref, Retraction Watch and PubMed together.
    rw = ret
    ret = {}
    for r in full:
        x = rw.get(r["key"]) or (rw.get(r["doi"]) if r["doi"] else None) or {}
        ret[r["key"]] = dict(doi=r["doi"], date=r["date"], two="+" in r["sources"], reasons=x.get("reasons", "") + (";Retract and Replace" if r["replaced"] else ""),
                             title=r["title"] or x.get("title") or "", journal=r["journal"] or x.get("journal") or "")
    if len(ret) < len(rw) * 0.98:
        raise RuntimeError(f"the master list has {len(ret)} papers and Retraction Watch alone has {len(rw)}")
    log(f"all fields: {len(ret)} retracted papers, {len(rw)} of them in Retraction Watch")
    # 1. reasons by year
    yearly = {}
    for r in rw.values():
        y = r["date"][:4]
        if y >= "2012":
            yearly.setdefault(y, {"year": y, **{g: 0 for g in GROUPS}})[reason_group(r["reasons"]) or OTHER] += 1
    # Named outright: the notice says "paper mill" or "compromised peer review". Looser labels, such as "concerns about peer
    # review", are in the yearly groups but not in this figure.
    since = str(int(today[:4]) - 2)
    late_rw = [codes(r["reasons"]) for r in rw.values() if r["date"][:4] >= since]
    named = {"since": since, "of": len(late_rw), "n": sum("Paper Mill" in x or "Compromised Peer Review" in x for x in late_rw)}
    # 2. publishers, and warnings never resolved
    P = {}
    for r in rw.values():
        p = P.setdefault(insights.publisher(r["publisher"]), dict(n=0, limited=0, removed=0, mill=0))
        p["n"] += 1
        p["limited"] += "Limited or No Information" in r["reasons"]
        p["removed"] += "Removed" in codes(r["reasons"])
        p["mill"] += reason_group(r["reasons"]) == GROUPS[0]
    table = [dict(publisher=k, retractions=p["n"], no_explanation_pct=round(100 * p["limited"] / p["n"]), removed_pct=round(100 * p["removed"] / p["n"]),
                  paper_mill_pct=round(100 * p["mill"] / p["n"])) for k, p in P.items() if p["n"] >= 500 and k != "Unknown"]
    table.sort(key=lambda r: -r["retractions"])
    after_ = collections.defaultdict(list)
    for r in rows:
        if r["doi"] and r["date"] and r["nature"] in ("Retraction", "Reinstatement", "Correction"):
            after_[r["doi"]].append(r["date"])
    eoc = {}
    for r in rows:
        if r["nature"] == "Expression of concern" and r["date"] and r["date"] <= today and r["doi"] and r["doi"].startswith("10."):
            eoc[r["doi"]] = min(r["date"], eoc.get(r["doi"], "9"))
    open_ = sum(not any(x >= d for x in after_[doi]) and doi not in ret for doi, d in eoc.items())
    # 3. every retracted paper in OpenAlex: authors, citations, funders
    dois = sorted(d for d in ret if d.startswith("10.") and not set(d) & set(",| "))
    chunks = [dois[i:i + 50] for i in range(0, len(dois), 50)]
    with cf.ThreadPoolExecutor(WORKERS) as ex:
        def one(ch):
            d = openalex("works", filter="doi:" + "|".join(ch), select="id,doi,title,publication_year,cited_by_count,primary_location,authorships,funders", **{"per-page": "100"})
            return d and d["results"]
        works = {}
        for res in every(ex, one, chunks, b):
            for w in res:
                d = norm_doi(w.get("doi"))
                if d in ret and (d not in works or (w["cited_by_count"] or 0) > works[d]["cited_by_count"]):
                    works[d] = w
        log(f"all fields: {len(works)} of {len(dois)} found in OpenAlex")
        if len(works) < 0.85 * len(dois):
            raise RuntimeError("too few papers found in OpenAlex")
        # 4. authors: the same person only if two of the papers also share a co-author or an institution
        by, info, names = collections.defaultdict(set), {}, {}
        for d, w in works.items():
            au, inst = set(), set()
            for a in w.get("authorships") or []:
                aid = (a.get("author") or {}).get("id")
                if aid:
                    au.add(aid); names[aid] = a["author"].get("display_name"); by[aid].add(d)
                inst |= {i["id"] for i in a.get("institutions") or [] if i.get("id")}
            info[d] = (au, inst)
        repeat = 0
        for aid, ds in by.items():
            if len(ds) > 1:
                repeat += any((info[x][0] & info[y][0]) - {aid} or info[x][1] & info[y][1] for x, y in itertools.islice(itertools.combinations(sorted(ds), 2), 4000))
        log(f"all fields: {repeat} authors with two or more retractions")
        # 5. papers published six months or more after a retraction that still cite the work
        def half_year(d):
            y, m = int(d[:4]), int(d[5:7]) + 7           # counted from the end of the retraction's month, so always at least six months
            return f"{y + (m - 1) // 12:04d}-{(m - 1) % 12 + 1:02d}-01"
        months = collections.defaultdict(list)
        for d, w in works.items():
            if w["cited_by_count"] and ret[d]["date"] and half_year(ret[d]["date"]) <= today:
                months[half_year(ret[d]["date"])].append(w["id"].rsplit("/", 1)[-1])
        jobs = [(m, v[i:i + 25]) for m, v in sorted(months.items()) for i in range(0, len(v), 25)]
        def citers(job):
            m, v = job
            r = in_pages(f"cites:{'|'.join(v)},from_publication_date:{m},type:article|review|book-chapter|preprint", "id")
            return None if r is None else [x["id"] for x in r]
        late = set()
        for r in every(ex, citers, jobs, b):
            late.update(r)
        log(f"all fields: {len(late)} papers cited a study six months or more after its retraction")
        # 6. the ten most-cited retracted papers
        top = most_cited(ret, works)
        def since(d):
            x = openalex("works", filter=f"cites:{works[d]['id'].rsplit('/', 1)[-1]},from_publication_date:{half_year(ret[d]['date'])}", **{"per-page": "1"})
            return x and x["meta"]
        cited = []
        for d, m in zip(top, every(ex, since, top, b)):
            w, (why, deceit) = works[d], plain(ret[d]["reasons"])
            cited.append(dict(doi=d, title=w.get("title") or ret[d]["title"], year=w.get("publication_year"), retracted=ret[d]["date"], why=why, deceit=deceit,
                              journal=((w.get("primary_location") or {}).get("source") or {}).get("display_name") or ret[d]["journal"], n=w["cited_by_count"], after=m["count"]))
    # 7. pulled for fraud or misrepresentation: the most-cited of the past year
    year_ago = (datetime.date.today() - datetime.timedelta(days=365)).isoformat()
    deceit = []
    for d, w in works.items():
        why, bad = plain(ret[d]["reasons"])
        if bad and (ret[d]["date"] or "") >= year_ago:
            deceit.append(dict(doi=d, title=w.get("title") or ret[d]["title"], year=w.get("publication_year"), retracted=ret[d]["date"], why=why, n=w["cited_by_count"],
                               journal=((w.get("primary_location") or {}).get("source") or {}).get("display_name") or ret[d]["journal"]))
    deceit.sort(key=lambda r: -r["n"])
    recent = [r for r in ret.values() if (r["date"] or "") >= year_ago]
    # 8. US federal funding
    fed = federal(works, ret, b)
    return dict(updated=now_iso(), asOf=today, retracted=len(ret), reasons_yearly=sorted(yearly.values(), key=lambda r: r["year"]),
                by_year=notice_years(ret, eoc),
                publishers=table, named_mill=named, concerns=dict(total=len(eoc), open=open_), repeat_authors=repeat, cited_after=len(late), cited_after_papers=sum(map(len, months.values())),
                most_cited=cited, deceit=dict(past_year=len(deceit), past_year_with_reason=sum(bool(codes(r["reasons"])) for r in recent), papers=deceit[:15]), federal=fed)


def federal(works, ret, b):
    fmap, ids = {}, list(federal_rates.FEDERAL)
    for i in range(0, len(ids), 50):
        d = openalex("funders", filter="ids.crossref:" + "|".join(ids[i:i + 50]), select="id,ids,works_count", **{"per-page": "100"})
        if not d:
            raise RuntimeError("funder lookup failed")
        for f in d["results"]:
            cr = str((f.get("ids") or {}).get("crossref")).rsplit("/", 1)[-1]
            if cr in federal_rates.FEDERAL:
                fmap[f["id"]] = (federal_rates.FEDERAL[cr], f.get("works_count") or 0)
    by, n_us, n_fed = collections.Counter(), 0, 0
    us = in_pages(US + ",is_retracted:true", "id,doi,funders")
    if us is None:
        raise RuntimeError("US papers lookup failed")
    for w in us:
        if norm_doi(w.get("doi")) not in ret:
            continue
        n_us += 1
        ag = {fmap[f["id"]][0] for f in w.get("funders") or [] if f["id"] in fmap}
        n_fed += bool(ag)
        by.update(ag)
    base = federal_rates._count(US)
    rows = []
    for a in sorted({v[0] for v in fmap.values()}):
        fs = sorted((k for k in fmap if fmap[k][0] == a), key=lambda k: -fmap[k][1])[:100]
        n = federal_rates._count(US + ",funders.id:" + "|".join(k.rsplit("/", 1)[-1] for k in fs))
        if n is None:
            raise RuntimeError("agency count failed")
        if n >= 20000:
            rows.append(dict(agency=federal_rates.NAMES.get(a, a), papers=n, retracted=by[a], per10k=round(1e4 * by[a] / n, 1)))
    return dict(rows=sorted(rows, key=lambda r: -r["papers"]), retracted_federal=n_fed, us=dict(papers=base, retracted=n_us, per10k=round(1e4 * n_us / base, 1)))


def check(new, old):
    """Refuse a result that can't be right, rather than publish it."""
    if new["retracted"] < 60_000 or not new["cited_after"] or not new["repeat_authors"] or len(new["most_cited"]) < 10:
        return "a section came back empty"
    if old:
        for k in ("retracted", "cited_after", "repeat_authors"):
            if new[k] < 0.8 * (old.get(k) or 0):
                return f"{k} fell from {old[k]} to {new[k]}"
    return None


def full_list():
    """The master list. Without the tracker's database (a run by hand), it stops here rather than count from one source."""
    import master
    c = common.db()
    c.executescript(master.SCHEMA)
    rows = [dict(zip(("key", "doi", "date", "title", "journal", "replaced", "sources"), r)) for r in
            c.execute("SELECT key, doi, date, title, journal, replaced, sources FROM retracted")]
    c.close()
    return rows


def run(minutes, path=None):
    try:
        old = json.load(open(OUT))
    except Exception:
        old = None
    if old and old.get("asOf", "") > (datetime.date.today() - datetime.timedelta(days=7)).isoformat() and not path:
        log("all fields: last count is under a week old")
        return
    rows = load(path)
    if not rows:
        log("all fields: the Retraction Watch download was missing or cut short; keeping the last figures")
        return
    try:
        new = compute(rows, Budget(minutes), full_list())
    except (RuntimeError, TimeoutError) as e:
        log(f"all fields: {e}; keeping the last figures")
        return
    bad = check(new, old)
    if bad:
        log(f"all fields: {bad}; keeping the last figures")
        return
    os.makedirs(common.SITE_DATA, exist_ok=True)
    with open(OUT, "w") as f:
        json.dump(new, f, separators=(",", ":"))
    log("all fields: written")


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 60, sys.argv[2] if len(sys.argv) > 2 else None)
