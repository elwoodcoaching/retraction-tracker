"""How often US federally funded papers are retracted, next to other US papers.

Everything comes from one source so the counts and the paper totals match:
OpenAlex articles in scope with at least one US-based author. Requiring a US
author drops foreign grants that OpenAlex misreads as the US "National Science
Foundation". Each retraction is then confirmed against the publisher's own
record in Crossref (a retraction, withdrawal or removal notice, or a title the
publisher marked as retracted) or the tracker's notices. Refreshed weekly.
"""
import datetime
import json
import os
import re
import urllib.parse

from common import SCOPE_FILTER, crossref, kv_get, kv_set, log, norm_doi, openalex, today

HERE = os.path.dirname(os.path.abspath(__file__))
FEDERAL = json.load(open(os.path.join(HERE, "federal_funders.json")))
US = SCOPE_FILTER + ",authorships.countries:US"
GONE = {"retraction", "withdrawal", "removal", "partial_retraction"}
MARK = re.compile(r"^\W*(retracted|withdrawn|removed|retraction)\b|\(retracted\)", re.I)
MIN_PAPERS = 5000  # below this a single retraction swings the rate too far to compare
NAMES = {"Other HHS": "Other Health and Human Services", "Veterans Affairs": "Department of Veterans Affairs"}


def _count(flt):
    d = openalex("works", filter=flt, **{"per-page": "1"})
    return d["meta"]["count"] if d else None


def compute(known=frozenset()):
    # OpenAlex funder ids for every federal agency and sub-agency.
    ids, fmap = list(FEDERAL), {}
    for i in range(0, len(ids), 50):
        d = openalex("funders", filter="ids.crossref:" + "|".join(ids[i:i + 50]), select="id,ids,works_count",
                     **{"per-page": "100"})
        if not d:
            return None
        for f in d["results"]:
            cr = str((f.get("ids") or {}).get("crossref")).rsplit("/", 1)[-1]
            if cr in FEDERAL:
                fmap[f["id"].rsplit("/", 1)[-1]] = (FEDERAL[cr], f.get("works_count") or 0)
    # Every retracted US-authored paper in scope, with its funders.
    works, page = [], 1
    while True:  # a few hundred papers, so plain page numbers are enough
        d = openalex("works", filter=US + ",is_retracted:true", page=str(page), sort="cited_by_count:desc",
                     select="doi,title,publication_year,cited_by_count,funders", **{"per-page": "200"})
        if not d:
            return None
        works += d["results"]
        if not d["results"] or len(works) >= d["meta"]["count"]:
            break
        page += 1
    gone = set(known)
    dois = [norm_doi(w["doi"]) for w in works]
    for i in range(0, len(dois), 50):
        d = crossref("works", filter=",".join("doi:" + x for x in dois[i:i + 50]), rows="50",
                     select="DOI,title,updated-by")
        if d:
            items = d["message"]["items"]
        else:  # one DOI with unusual characters can sink the whole batch: ask one at a time
            one = [crossref("works/" + urllib.parse.quote(x, safe="")) for x in dois[i:i + 50]]
            items = [o["message"] for o in one if o]
            if len(items) < 0.8 * len(one):
                return None
        for it in items:
            if any(u.get("type") in GONE for u in it.get("updated-by") or []) or MARK.search((it.get("title") or [""])[0]):
                gone.add(norm_doi(it["DOI"]))
    kept, by, cases = 0, {}, []
    for w in works:
        doi = norm_doi(w["doi"])
        if doi not in gone and not MARK.search(w.get("title") or ""):
            continue
        kept += 1
        ag = sorted({fmap[k][0] for k in (f["id"].rsplit("/", 1)[-1] for f in w.get("funders") or []) if k in fmap})
        for a in ag:
            by[a] = by.get(a, 0) + 1
        if ag:
            cases.append({"doi": doi, "title": w.get("title"), "agencies": [NAMES.get(a, a) for a in ag],
                          "cites": w.get("cited_by_count") or 0, "published": w.get("publication_year")})
    base = _count(US)
    if not base:
        return None
    rows = []
    for a in sorted({v[0] for v in fmap.values()}):
        # OpenAlex takes 100 ids per filter: an agency's 100 largest funders cover nearly all of its papers.
        fs = sorted((k for k in fmap if fmap[k][0] == a), key=lambda k: -fmap[k][1])[:100]
        n = _count(US + ",funders.id:" + "|".join(fs))
        if n is None:
            return None
        if n >= MIN_PAPERS:
            rows.append({"agency": NAMES.get(a, a), "papers": n, "retracted": by.get(a, 0),
                         "per10k": round(1e4 * by.get(a, 0) / n, 1)})
    cases.sort(key=lambda x: -x["cites"])
    return {"asOf": today(), "rows": sorted(rows, key=lambda r: -r["papers"]), "retracted_federal": len(cases),
            "us": {"papers": base, "retracted": kept, "per10k": round(1e4 * kept / base, 1)}, "cases": cases[:10],
            "unconfirmed": len(works) - kept}


def run(c):
    cached = kv_get(c, "federal_rates")
    if cached and cached.get("on", "") >= (datetime.date.today() - datetime.timedelta(days=7)).isoformat():
        return cached["data"]
    known = {r[0] for r in c.execute("SELECT target_doi FROM notices WHERE kind='Retraction' "
                                     "UNION SELECT target_doi FROM rw WHERE nature='Retraction'")}
    data = compute(known)
    if not data:
        log("federal rates: a lookup failed, keeping the last figures")
        return (cached or {}).get("data")
    kv_set(c, "federal_rates", {"on": today(), "data": data})
    return data
