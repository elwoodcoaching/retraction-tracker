"""Turn the tracker's database into the small JSON files the site reads,
and run the review queue through GitHub Issues.

Review: autoreview.py decides what is routine, what is already settled and what needs
a person. Anything that needs judgment waits on one standing list in the private repo and
never reaches the site without a tick there.
"""
import datetime
import json
import os
import sys
import urllib.request

FEDERAL_IDS = set(json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "federal_funders.json"))))

import common
import funders_adj
import insights
import federal_rates
from common import (FIELDS, RW_GROUPS, SCOPE_FILTER, SITE_DATA, db, ensure_titles, kv_get, kv_set, log,
                    now_iso, openalex, reason_group, today)

# Review issues can go to a different (private) repo, so unreviewed flags never appear in public.
if os.environ.get("TRACKER_REVIEW_REPO"):
    REPO = os.environ["TRACKER_REVIEW_REPO"]
    TOKEN = os.environ.get("TRACKER_REVIEW_TOKEN") or None  # no token: review issues stay off
else:
    REPO = os.environ.get("GITHUB_REPOSITORY")
    TOKEN = os.environ.get("GITHUB_TOKEN")
KIND_LABEL = {"metadata": "Publisher metadata", "fulltext": "Full text", "history": "Full text, against an archived copy",
              "doi": "DOI record", "ghost": "Missing from the record", "deep": "Full text", "page": "Paper's web page", "data": "Linked data and supplements", "vanished": "Paper's web page"}


def gh(method, path, body=None):
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json",
                                          "User-Agent": "asturias-integrity-tracker"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"null")
    except Exception as e:
        log("github:", method, path, e)
        return None


def series(c):
    """Notices for papers in scope, by year and by month."""
    rows = c.execute("""
        SELECT n.kind, substr(n.date,1,7), s.field, COUNT(*) FROM notices n JOIN scope s ON s.doi=n.target_doi
        WHERE n.date IS NOT NULL AND n.date <= date('now') AND n.kind='Correction' GROUP BY 1,2,3
        UNION ALL
        SELECT 'Retraction', substr(MIN(d),1,7), field, 1 FROM (
            SELECT n.target_doi t, n.date d, s.field field FROM notices n JOIN scope s ON s.doi=n.target_doi
              WHERE n.kind='Retraction' AND n.date IS NOT NULL AND n.date <= date('now')
            UNION ALL
            SELECT r.target_doi, r.date, s.field FROM rw r JOIN scope s ON s.doi=r.target_doi
              WHERE r.nature='Retraction' AND r.date IS NOT NULL AND r.date <= date('now')) GROUP BY t
        UNION ALL
        SELECT 'Expression of concern', substr(r.date,1,7), s.field, COUNT(*) FROM rw r JOIN scope s ON s.doi=r.target_doi
        WHERE r.nature='Expression of concern' AND r.date IS NOT NULL AND r.date <= date('now') GROUP BY 2,3""").fetchall()
    monthly = {}
    for kind, ym, field, n in rows:
        if not ym or ym < "2005-01":
            continue
        m = monthly.setdefault(ym, {"month": ym, "Correction": 0, "Retraction": 0, "Expression of concern": 0,
                                    "fields": {}})
        m[kind] += n
        f = m["fields"].setdefault(FIELDS.get(field, "Other"), {"Correction": 0, "Retraction": 0, "Expression of concern": 0})
        f[kind] += n
    out = sorted(monthly.values(), key=lambda x: x["month"])
    yearly = {}
    for m in out:
        y = yearly.setdefault(m["month"][:4], {"year": m["month"][:4], "Correction": 0, "Retraction": 0, "Expression of concern": 0})
        for k in ("Correction", "Retraction", "Expression of concern"):
            y[k] += m[k]
    return out, sorted(yearly.values(), key=lambda x: x["year"])


def papers_by_year(c):
    """Papers in scope published each year (from OpenAlex), refreshed weekly."""
    cached = kv_get(c, "pubs_by_year")
    if cached and cached.get("on", "") >= (datetime.date.today() - datetime.timedelta(days=7)).isoformat():
        return {int(k): v for k, v in cached["n"].items()}
    d = openalex("works", filter=SCOPE_FILTER, group_by="publication_year")
    if not d:
        return {int(k): v for k, v in (cached or {}).get("n", {}).items()}
    n = {int(g["key"]): g["count"] for g in d.get("group_by", []) if str(g.get("key", "")).isdigit()}
    kv_set(c, "pubs_by_year", {"on": today(), "n": n})
    return n


BATCH = 15


def rates(c, pubs):
    """Notices per 10,000 papers per year, by month, on papers of a fixed minimum age.

    Most corrections land on papers published that year or the year before.
    The scope stops at papers published in 2025, so counting every notice would
    make the latest year look artificially low. Instead each line counts only
    notices on papers at least one year old (or three) when the notice
    appeared, divided by every paper in scope published that long ago.
    Averaged over the trailing 12 months, which also evens out notices dated
    by year only; the month in progress is left out. A second line leaves out
    batches (one journal correcting 15+ older papers in a month).
    "At least one year old" means published in an earlier calendar year."""
    rows = c.execute("""SELECT substr(n.date,1,7), s.year, n.kind, s.src, COUNT(*) FROM notices n
        JOIN scope s ON s.doi=n.target_doi WHERE n.date IS NOT NULL AND n.date < ?
        GROUP BY 1,2,3,4""", (today()[:7] + "-01",)).fetchall()
    # Batches: one journal correcting BATCH+ older papers in a single month (often a
    # licence, funding or declarations sweep). Shown as a separate line, never dropped.
    jm = {}
    for ym, py, kind, src, n in rows:
        if kind == "Correction" and ym and py and py <= int(ym[:4]) - 1:
            jm[(ym, src)] = jm.get((ym, src), 0) + n
    cnt = {}
    for ym, py, kind, src, n in rows:
        if not ym or ym < "2009-01" or not py:
            continue
        y = int(ym[:4])
        m = cnt.setdefault(ym, {"c1": 0, "c3": 0, "r1": 0, "cb": 0})
        if kind == "Correction" and py <= y - 1:
            m["c1"] += n
            if jm.get((ym, src), 0) < BATCH or src is None:
                m["cb"] += n
        if kind == "Correction" and py <= y - 3:
            m["c3"] += n
        if kind == "Retraction" and py <= y - 1:
            m["r1"] += n
    months = sorted(cnt)
    out = []
    for i, ym in enumerate(months):
        if ym < "2010-01":
            continue
        y = int(ym[:4])
        b1 = sum(v for k, v in pubs.items() if 2005 <= k <= y - 1)
        b3 = sum(v for k, v in pubs.items() if 2005 <= k <= y - 3)
        win = [cnt[months[j]] for j in range(max(0, i - 11), i + 1)]
        avg = lambda k: sum(w[k] for w in win) / len(win)
        if b3 < 50000 or i < 11:
            continue
        out.append({"month": ym,
                    "Correction": round(avg("c1") * 12 * 10000 / b1, 3),
                    "CorrectionNoBatch": round(avg("cb") * 12 * 10000 / b1, 3),
                    "CorrectionOld": round(avg("c3") * 12 * 10000 / b3, 3),
                    "Retraction": round(avg("r1") * 12 * 10000 / b1, 3),
                    "n_corr": cnt[ym]["c1"], "n_retr": cnt[ym]["r1"]})
    return out


def retraction_detail(c):
    """Why papers are retracted, how far back retractions reach, and which
    retracted papers are cited most (and still cited after retraction)."""
    names = [g for g, _ in RW_GROUPS] + ["objections or complaints", "other or not stated"]
    rows = c.execute("""SELECT r.target_doi, MIN(r.date), r.reasons, s.year, s.cites FROM rw r JOIN scope s ON s.doi=r.target_doi
        WHERE r.nature='Retraction' AND r.date IS NOT NULL AND r.date <= date('now') GROUP BY r.target_doi""").fetchall()
    yearly, old = {}, {}
    for doi, d, reasons, py, cites in rows:
        y = d[:4]
        if y < "2012":
            continue
        g = reason_group(reasons) or "other or not stated"
        yr = yearly.setdefault(y, {"year": y, **{n: 0 for n in names}})
        yr[g] += 1
        if py and int(y) - py >= 3:
            o = old.setdefault(y, {"year": y, "total": 0, **{n: 0 for n in names}})
            o["total"] += 1
            o[g] += 1
    for y, o in old.items():
        o["share"] = round(100 * o["total"] / max(1, sum(v for k, v in yearly[y].items() if k != "year")))
    # Most-cited retracted papers, with citations received in the years after retraction.
    top = sorted(rows, key=lambda r: -(r[4] or 0))[:12]
    cby = {}
    for i in range(0, len(top), 50):
        d = openalex("works", filter="doi:" + "|".join(r[0] for r in top[i:i + 50]),
                     select="doi,title,counts_by_year,primary_location", **{"per-page": "50"})
        for w in (d or {}).get("results", []):
            cby[(w.get("doi") or "").replace("https://doi.org/", "").lower()] = w
    toplist = []
    for doi, d, reasons, py, cites in top:
        w = cby.get(doi, {})
        after = sum(x["cited_by_count"] for x in w.get("counts_by_year") or [] if x["year"] > int(d[:4]))
        toplist.append({"doi": doi, "title": w.get("title"), "journal": (((w.get("primary_location") or {}).get("source") or {}).get("display_name")),
                        "published": py, "retracted": d[:4], "cites": max(cites or 0, after), "cites_after": after,
                        "reason": reason_group(reasons) or "other or not stated"})
    # Citations after retraction, across all retracted papers in scope (refreshed weekly).
    z = kv_get(c, "zombie")
    if not z or z.get("on", "") < (datetime.date.today() - datetime.timedelta(days=7)).isoformat():
        total = papers = 0
        missed = common.MISSED
        when = {r[0]: int(r[1][:4]) for r in rows}
        dois = list(when)
        for i in range(0, len(dois), 50):
            d = openalex("works", filter="doi:" + "|".join(dois[i:i + 50]), select="doi,counts_by_year", **{"per-page": "50"})
            for w in (d or {}).get("results", []):
                k = (w.get("doi") or "").replace("https://doi.org/", "").lower()
                a = sum(x["cited_by_count"] for x in w.get("counts_by_year") or [] if x["year"] > when.get(k, 9999))
                total += a
                papers += a > 0
        z = {"on": today(), "citations": total, "papers": papers, "retracted": len(rows)}
        if common.MISSED == missed:          # a count made while a service was down is shown nowhere and redone tomorrow
            kv_set(c, "zombie", z)
    return {"reasons_yearly": sorted(yearly.values(), key=lambda x: x["year"]),
            "older": sorted(old.values(), key=lambda x: x["year"]), "top_retracted": toplist,
            "zombie": {k: v for k, v in z.items() if k != "on"}}


def _poisson_sf(k, lam):
    """P(X >= k) for a Poisson(lam) count, without SciPy."""
    import math
    if k <= 0:
        return 1.0
    term = math.exp(-lam)
    cdf = term
    for i in range(1, k):
        term *= lam / i
        cdf += term
    return max(0.0, 1.0 - cdf)


def _bh(rows):
    """Benjamini-Hochberg adjustment, so testing ~200 funders doesn't manufacture outliers."""
    rows.sort(key=lambda r: r["p"])
    m = len(rows)
    for i, r in enumerate(rows):
        r["q"] = min(1.0, r["p"] * m / (i + 1))
    for i in range(m - 2, -1, -1):
        rows[i]["q"] = min(rows[i]["q"], rows[i + 1]["q"])
    return rows


def funder_rates(c):
    """Which funders' papers are retracted (OpenAlex) or corrected (Crossref notices) at unusual rates.

    Base: papers in scope that list any funder. Each funder with 2,000+ papers in
    scope is tested against that base rate (Poisson), adjusted for testing many
    funders at once. Cached for a week."""
    cached = kv_get(c, "funder_rates")
    if cached and cached.get("on", "") >= (datetime.date.today() - datetime.timedelta(days=7)).isoformat():
        return cached["data"]
    g_all = openalex("works", filter=SCOPE_FILTER, group_by="funders.id", **{"per-page": "200"})
    g_ret = openalex("works", filter=SCOPE_FILTER + ",is_retracted:true", group_by="funders.id", **{"per-page": "200"})
    f_all = openalex("works", filter=SCOPE_FILTER + ",funders.id:!null", **{"per-page": "1"})
    f_ret = openalex("works", filter=SCOPE_FILTER + ",funders.id:!null,is_retracted:true", **{"per-page": "1"})
    if not (g_all and g_ret and f_all and f_ret):
        return (cached or {}).get("data")
    N, R = f_all["meta"]["count"], f_ret["meta"]["count"]
    papers = {g["key"].rsplit("/", 1)[-1]: [g["key_display_name"], g["count"]] for g in g_all["group_by"]}
    retr = {g["key"].rsplit("/", 1)[-1]: g["count"] for g in g_ret["group_by"]}
    for fid in retr:
        if fid not in papers:
            d = openalex("works", filter=SCOPE_FILTER + f",funders.id:{fid}", **{"per-page": "1"})
            nm = next((g["key_display_name"] for g in g_ret["group_by"] if g["key"].endswith(fid)), fid)
            papers[fid] = [nm, d["meta"]["count"] if d else 0]
    # Crossref funder id for each OpenAlex funder, to count corrections from the tracker's own notices.
    xmap, ids = {}, list(papers)
    for i in range(0, len(ids), 50):
        d = openalex("funders", filter="openalex_id:" + "|".join(ids[i:i + 50]), select="id,ids,country_code", **{"per-page": "50"})
        for f in (d or {}).get("results", []):
            cr = (f.get("ids") or {}).get("crossref")
            xmap[f["id"].rsplit("/", 1)[-1]] = (str(cr).rsplit("/", 1)[-1] if cr else None, f.get("country_code"))
    corr_by, any_funded = {}, 0
    # One row per corrected paper (an earlier version de-duplicated identical funder lists by mistake).
    for (fs,) in c.execute("""SELECT f.funders FROM funding f WHERE EXISTS(
                              SELECT 1 FROM notices n WHERE n.target_doi=f.doi AND n.kind='Correction')"""):
        fs = json.loads(fs or "[]")
        any_funded += bool(fs)
        for cid in {x.get("id") for x in fs if x.get("id")}:
            corr_by[cid] = corr_by.get(cid, 0) + 1
    rb, cb = R / N, any_funded / N
    ret_rows, cor_rows = [], []
    for fid, (name, n) in papers.items():
        if n < 2000:
            continue
        cid, cc = xmap.get(fid, (None, None))
        k = retr.get(fid, 0)
        ret_rows.append({"funder": name, "country": cc, "papers": n, "count": k,
                         "per10k": round(k / n * 1e4, 1), "ratio": round(k / n / rb, 2), "p": _poisson_sf(k, n * rb)})
        if cid:
            k2 = corr_by.get(cid, 0)
            cor_rows.append({"funder": name, "country": cc, "papers": n, "count": k2,
                             "per10k": round(k2 / n * 1e4, 1), "ratio": round(k2 / n / cb, 2), "p": _poisson_sf(k2, n * cb)})
    out = {"base_retraction_per10k": round(rb * 1e4, 1), "base_correction_per10k": round(cb * 1e4, 1),
           "funded_papers": N,
           "retractions": [r for r in _bh(ret_rows)], "corrections": [r for r in _bh(cor_rows)]}
    for k in ("retractions", "corrections"):
        out[k] = sorted(out[k], key=lambda r: -r["ratio"])
        for r in out[k]:
            r["flag"] = r["q"] < 0.01 and r["ratio"] >= 1.5
            r["q"] = float(f"{r['q']:.2g}")
            del r["p"]
    kv_set(c, "funder_ids", {fid: {"name": name, "crossref": xmap.get(fid, (None, None))[0]}
                             for fid, (name, n) in papers.items() if n >= 2000})
    kv_set(c, "funder_rates", {"on": today(), "data": out})
    return out


def federal(c):
    """Corrected and retracted papers that list US federal funding, by agency."""
    rows = c.execute("""SELECT f.doi, f.federal, f.funders,
            EXISTS(SELECT 1 FROM notices n WHERE n.target_doi=f.doi AND n.kind='Retraction')
              OR EXISTS(SELECT 1 FROM rw r WHERE r.target_doi=f.doi AND r.nature='Retraction') AS retracted,
            EXISTS(SELECT 1 FROM notices n WHERE n.target_doi=f.doi AND n.kind='Correction') AS corrected,
            s.cites, s.year
        FROM funding f JOIN scope s ON s.doi=f.doi WHERE f.federal != '[]'""").fetchall()
    by = {}
    for doi, fed, fs, ret, cor, cites, yr in rows:
        for a in json.loads(fed):
            x = by.setdefault(a, {"agency": a, "retracted": 0, "corrected": 0})
            x["retracted"] += bool(ret)
            x["corrected"] += bool(cor)
    top = sorted([r for r in rows if r[3]], key=lambda r: -(r[5] or 0))[:12]
    ensure_titles(c, [r[0] for r in top])
    cases = []
    for doi, fed, fs, ret, cor, cites, yr in top:
        t = c.execute("SELECT title FROM titles WHERE doi=?", (doi,)).fetchone()
        awards = [a for f in json.loads(fs) if f.get("id") in FEDERAL_IDS for a in (f.get("award") or [])][:4]
        cases.append({"doi": doi, "title": t[0] if t else None, "agencies": json.loads(fed), "awards": awards,
                      "cites": cites, "published": yr})
    try:
        rates_ = federal_rates.run(c)
    except Exception as e:  # the rest of the section still publishes
        log(f"federal rates failed: {e}")
        rates_ = None
    total_ret = c.execute("""SELECT COUNT(DISTINCT d) FROM (SELECT target_doi d FROM notices WHERE kind='Retraction'
                             UNION SELECT target_doi FROM rw WHERE nature='Retraction') x JOIN scope s ON s.doi=x.d""").fetchone()[0]
    return {"agencies": sorted(by.values(), key=lambda x: -(x["retracted"] * 10 + x["corrected"])),
            "retracted_federal": sum(1 for r in rows if r[3]), "corrected_federal": sum(1 for r in rows if r[4]),
            "retracted_total": total_ret, "cases": cases, "rates": rates_}


def prominent(c):
    """Corrections and retractions on prominent papers or people (250+ citations, or 100+ with an author whose h-index is 60+)."""
    yearly = {}
    for kind, y, n in c.execute("""SELECT n.kind, substr(n.date,1,4), COUNT(DISTINCT n.target_doi) FROM notices n
            JOIN prominence p ON p.doi=n.target_doi WHERE p.prominent=1 AND n.date<=date('now') GROUP BY 1,2"""):
        kind = {"Withdrawal": "Retraction", "Removal": "Retraction"}.get(kind, kind)
        if y and y >= "2012" and kind in ("Correction", "Retraction"):
            yearly.setdefault(y, {"year": y, "Correction": 0, "Retraction": 0})[kind] += n
    since = (datetime.date.today() - datetime.timedelta(days=730)).isoformat()
    recent = c.execute("""SELECT n.date, n.kind, n.target_doi, p.cites, p.top_author, p.top_h, p.authors, j.name
        FROM notices n JOIN prominence p ON p.doi=n.target_doi JOIN scope s ON s.doi=n.target_doi
        LEFT JOIN src j ON j.src=s.src
        WHERE p.prominent=1 AND n.date>=? AND n.date<=date('now') ORDER BY (n.kind='Retraction') DESC, p.cites DESC LIMIT 40""",
                       (since,)).fetchall()
    ensure_titles(c, [r[2] for r in recent])
    cases = []
    for d, k, doi, cites, ta, th, auth, j in recent:
        t = c.execute("SELECT title FROM titles WHERE doi=?", (doi,)).fetchone()
        names = [a["name"] for a in json.loads(auth or "[]")]
        rw = c.execute("SELECT GROUP_CONCAT(reasons,';') FROM rw WHERE target_doi=? AND nature=?", (doi, k)).fetchone()[0]
        cases.append({"date": d, "kind": k, "doi": doi, "title": t[0] if t else None, "journal": j, "cites": cites,
                      "authors": names[:4], "first_author": names[0] if names else None,
                      "top_author": ta, "top_h": th, "reason": reason_group(rw) if rw else None})
    return {"yearly": sorted(yearly.values(), key=lambda x: x["year"]), "recent": cases[:25]}


PREV = {}


DOMAIN_ORDER = ["Social Sciences", "Health Sciences", "Life Sciences", "Physical Sciences"]
KGROUP = {"Retraction": "retractions", "Partial retraction": "retractions", "Concern": "concerns",
          "Withdrawal": "withdrawals", "Removal": "withdrawals", "Correction": "corrections"}


CONCERNS = """SELECT target_doi, MIN(date) FROM (
    SELECT target_doi, date FROM notices WHERE kind='Concern' AND date IS NOT NULL
    UNION ALL SELECT target_doi, date FROM rw WHERE nature='Expression of concern' AND date IS NOT NULL) GROUP BY target_doi"""


def monthly_by_field(c, months=12):
    """Corrections, retractions and expressions of concern per finished month, for every field and each domain.
    Each correction notice counts once per paper; a retraction or concern counts once per paper, at its first date.
    The page holds the older months in data/notices-by-field.json, counted the same way."""
    t = datetime.date.today()
    ym = []
    y, m = t.year, t.month
    for _ in range(months):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        ym.append(f"{y:04d}-{m:02d}")
    ym.reverse()
    dom = {d: v for d, v in c.execute("SELECT doi, domain FROM nfield WHERE domain IS NOT NULL")}
    dom.update({d: "Social Sciences" for d, in c.execute("""SELECT s.doi FROM scope s WHERE s.doi IN
        (SELECT target_doi FROM notices UNION SELECT target_doi FROM rw UNION SELECT doi FROM retracted WHERE doi IS NOT NULL)""")})
    out = {k: {x: [0, 0, 0] for x in ym} for k in ["All"] + DOMAIN_ORDER}

    def add(doi, date, i):
        x = (date or "")[:7]
        if x in out["All"]:
            out["All"][x][i] += 1
            if dom.get(doi) in out:
                out[dom[doi]][x][i] += 1
    for doi, d in c.execute("SELECT DISTINCT target_doi, date FROM notices WHERE kind='Correction' AND date >= ?", (ym[0],)):
        add(doi, d, 0)
    for doi, d in c.execute("SELECT COALESCE(doi, key), date FROM retracted WHERE date IS NOT NULL"):
        add(doi, d, 1)
    for doi, d in c.execute(CONCERNS):
        add(doi, d, 2)
    # Months already published stay, so the chart's history keeps growing after they leave this 12-month window.
    old = ((PREV.get("all_fields") or {}).get("monthly")) or {}
    past = [i for i, x in enumerate(old.get("months") or []) if x < ym[0]]
    keep = {k: [old["fields"][k][i] for i in past] if k in (old.get("fields") or {}) else [[0, 0, 0]] * len(past) for k in out}
    return {"months": [old["months"][i] for i in past] + ym, "fields": {k: keep[k] + [v[x] for x in ym] for k, v in out.items()}}


def all_fields(c):
    """Notices of the past year in every field, by OpenAlex domain, for the all-fields board and counts.
    Papers in the deep-tracking scope (social science, psychology) count as Social Sciences."""
    since = (datetime.date.today() - datetime.timedelta(days=366)).isoformat()
    rows = c.execute("""
        SELECT n.date, n.kind, n.target_doi, 'Social Sciences', t.title, j.name, s.cites FROM notices n
          JOIN scope s ON s.doi=n.target_doi LEFT JOIN titles t ON t.doi=n.target_doi LEFT JOIN src j ON j.src=s.src
          WHERE n.kind!='Retraction' AND n.date >= ? AND n.date <= date('now')
        UNION ALL
        SELECT r.date, 'Retraction', r.doi, 'Social Sciences', COALESCE(t.title, r.title), COALESCE(j.name, r.journal), s.cites FROM retracted r
          JOIN scope s ON s.doi=r.doi LEFT JOIN titles t ON t.doi=r.doi LEFT JOIN src j ON j.src=s.src
          WHERE r.date >= ? AND r.date <= date('now')
        UNION ALL
        SELECT r.date, 'Retraction', r.doi, f.domain, COALESCE(NULLIF(f.title,''), r.title), COALESCE(NULLIF(f.journal,''), r.journal), f.cites FROM retracted r
          JOIN nfield f ON f.doi=r.doi WHERE r.date >= ? AND r.date <= date('now') AND f.domain IS NOT NULL
          AND r.doi NOT IN (SELECT doi FROM scope)
        UNION ALL
        SELECT n.date, n.kind, n.target_doi, f.domain, f.title, COALESCE(NULLIF(f.journal,''), n.journal), f.cites FROM notices n
          JOIN nfield f ON f.doi=n.target_doi WHERE n.kind!='Retraction' AND n.date >= ? AND n.date <= date('now') AND f.domain IS NOT NULL
          AND n.target_doi NOT IN (SELECT doi FROM scope)""", (since,) * 4).fetchall()
    # A retracted paper's own retraction notice, filed as a correction, must not show it as merely corrected.
    pulled = {(r[2], r[0]) for r in rows if r[1] == "Retraction"}
    rows = [r for r in rows if r[1] != "Correction" or (r[2], r[0]) not in pulled]
    today_ = datetime.date.today()
    # Only publish once nearly every paper in the past month's notices has a field; until then the page
    # keeps its social-science board rather than showing partial counts as if they were complete.
    m = (today_ - datetime.timedelta(days=30)).isoformat()
    named, tagged = c.execute("""SELECT COUNT(*), SUM(d IN (SELECT doi FROM scope) OR d IN
        (SELECT doi FROM nfield WHERE domain IS NOT NULL)) FROM (SELECT DISTINCT target_doi d FROM notices
        WHERE date > ? AND date <= date('now'))""", (m,)).fetchone()
    if not named or (tagged or 0) < 0.85 * named:
        log(f"publish: all-fields board waiting ({tagged or 0} of {named} recent papers have a field)")
        return None
    windows = {"day": 1, "week": 7, "month": 30, "year": 365}
    end = today_.isoformat()
    dom_of = dict(c.execute("SELECT doi, domain FROM nfield WHERE domain IS NOT NULL").fetchall())
    dom_of.update((d, "Social Sciences") for (d,) in c.execute(
        "SELECT target_doi FROM notices WHERE target_doi IN (SELECT doi FROM scope) UNION "
        "SELECT target_doi FROM rw WHERE target_doi IN (SELECT doi FROM scope) UNION "
        "SELECT doi FROM retracted WHERE doi IN (SELECT doi FROM scope)"))
    first = {"retractions": dict(c.execute("SELECT COALESCE(doi, key), date FROM retracted WHERE date IS NOT NULL").fetchall()),
             "concerns": dict(c.execute(CONCERNS).fetchall())}
    every = c.execute("SELECT kind, target_doi, date FROM notices WHERE date >= ? AND date <= date('now')", (since,)).fetchall()
    counts, recent = {}, {}
    for dom in ["All"] + DOMAIN_ORDER:
        sel = [r for r in rows if dom == "All" or r[3] == dom]
        cnt = {}
        for g in ("retractions", "concerns", "withdrawals", "corrections"):
            cnt[g] = {}
            for w, days in windows.items():
                cut = (today_ - datetime.timedelta(days=days)).isoformat()
                if g in first:  # same count as the monthly chart: each paper once, at its first date, from both sources
                    cnt[g][w] = sum(1 for doi, d in first[g].items() if cut < d <= end and (dom == "All" or dom_of.get(doi) == dom))
                elif dom == "All":
                    cnt[g][w] = len({doi for k, doi, d in every if KGROUP.get(k) == g and d > cut})
                else:
                    cnt[g][w] = len({r[2] for r in sel if KGROUP.get(r[1]) == g and r[0] > cut})
        counts[dom] = cnt
        sel.sort(key=lambda r: (r[0], r[1] != "Correction", r[6] or 0), reverse=True)
        keep = [r for r in sel if r[1] != "Correction"][:30] + [r for r in sel if r[1] == "Correction"][:15]
        keep.sort(key=lambda r: r[0], reverse=True)
        recent[dom] = keep
    need = {r[2] for v in recent.values() for r in v if not r[4]}
    if need:
        ensure_titles(c, list(need))
    tt = {d: t for d, t in c.execute("SELECT doi, title FROM titles WHERE doi IN (%s)" % ",".join("?" * len(need)), list(need))} if need else {}
    import allfields
    why = {}
    for doi in {r[2] for v in recent.values() for r in v}:
        rs = c.execute("SELECT reasons FROM rw WHERE target_doi=? AND nature IN ('Retraction','Expression of concern') ORDER BY nature='Retraction' DESC, date DESC LIMIT 1", (doi,)).fetchone()
        if rs and allfields.plain(rs[0])[0]:
            why[doi] = allfields.plain(rs[0])[0]
    out = {k: [{"date": d, "kind": kd, "doi": doi, "domain": dm, "title": t or tt.get(doi, ""), "journal": j or "", **({"why": why[doi]} if doi in why and kd != "Correction" else {})}
               for d, kd, doi, dm, t, j, _ in v] for k, v in recent.items()}
    import master
    return {"domains": DOMAIN_ORDER, "sources": master.sources(c), "counts": counts, "recent": out, "monthly": monthly_by_field(c),
            "batches": sorted((dict(v, notice=k) for k, v in (kv_get(c, "batches") or {}).items()
                               if (v.get("registered") or "") >= since), key=lambda v: v["registered"], reverse=True)[:20],
            "own_record_only": c.execute("SELECT COUNT(DISTINCT target_doi) FROM notices WHERE notice_doi=target_doi AND date>=?", (since,)).fetchone()[0],
            "tagged": c.execute("SELECT COUNT(*) FROM nfield WHERE domain IS NOT NULL").fetchone()[0]}


NEEDS_WEB = ("retractions", "funders", "federal", "prominent")     # built partly from live look-ups, so half an answer is worse than last week's


def safe(name, fn, *args):
    """Build one section; if it fails (e.g. the database is still filling in), keep the last published version."""
    try:
        before = common.MISSED
        out = fn(*args)
        if name in NEEDS_WEB and common.MISSED > before and PREV.get(name):
            raise RuntimeError("a service it needs was not answering")
        return out
    except Exception as e:
        log(f"publish: section {name} failed ({type(e).__name__}: {e}); keeping the last published version")
        return PREV.get(name) if name != "funders_adjusted" else (PREV.get("funders") or {}).get("adjusted")


def run():
    global PREV
    try:                      # every-field figures, once a week; on any trouble the last published file stays
        import allfields
        import master as m_
        c0 = db()
        c0.executescript(m_.SCHEMA)
        bad = m_.problems(c0)
        c0.close()
        if bad:
            raise RuntimeError("the master list failed its checks: " + "; ".join(bad)[:300])
        allfields.run(25)
    except Exception as e:
        log(f"publish: all-fields figures failed ({type(e).__name__}: {e}); keeping the last ones")
    try:
        with open(os.path.join(SITE_DATA, "summary.json")) as f:
            PREV = json.load(f)
    except Exception:
        PREV = {}
    common.Budget(18)         # a fresh clock: nothing below may wait past it, so the summary is always written
    c = db()
    import master
    c.executescript(master.SCHEMA)
    papers = c.execute("SELECT COUNT(*) FROM scope").fetchone()[0]
    prev_papers = ((PREV.get("scope") or {}).get("papers")) or 0
    if prev_papers and papers < 0.9 * prev_papers:
        log(f"publish: database still building ({papers} of about {prev_papers} papers in scope); keeping the published site data")
        return
    import autoreview
    autoreview.run(c, "main")
    os.makedirs(SITE_DATA, exist_ok=True)
    monthly, yearly = series(c)
    since = (datetime.date.today() - datetime.timedelta(days=365)).isoformat()
    journals = [{"journal": j, "corrections": a, "retractions": b} for j, a, b in c.execute("""
        SELECT j.name, SUM(n.kind='Correction'), SUM(n.kind='Retraction') FROM notices n
        JOIN scope s ON s.doi=n.target_doi JOIN src j ON j.src=s.src
        WHERE n.date >= ? GROUP BY j.name ORDER BY COUNT(*) DESC LIMIT 15""", (since,))]
    rec = c.execute("""SELECT n.date, n.kind, n.target_doi FROM notices n JOIN scope s ON s.doi=n.target_doi
        WHERE n.date <= date('now') ORDER BY n.date DESC LIMIT 40""").fetchall()
    appr = [r[0] for r in c.execute("SELECT doi FROM changes WHERE status='approved'")]
    ensure_titles(c, [r[2] for r in rec] + appr)
    recent = [{"date": d, "kind": k, "doi": doi, "title": t, "journal": j} for d, k, doi, t, j in c.execute(f"""
        SELECT n.date, n.kind, n.target_doi, t.title, j.name FROM notices n JOIN scope s ON s.doi=n.target_doi
        LEFT JOIN titles t ON t.doi=n.target_doi LEFT JOIN src j ON j.src=s.src
        WHERE n.date <= date('now') ORDER BY n.date DESC LIMIT 40""")]
    q = lambda sql: c.execute(sql).fetchone()[0]

    def qs(sql):  # tables a newer step creates may not exist yet on an older database
        try:
            return c.execute(sql).fetchone()[0]
        except Exception:
            return 0
    wrong = master.problems(c, PREV.get("all_fields"))      # the gate: a list that fails its checks is never published
    for w in wrong:
        log("publish: NOT PUBLISHED:", w)
    summary = {
        "updated": now_iso(), "gate": wrong,
        "scope": {"papers": q("SELECT COUNT(*) FROM scope"),
                  "by_field": {FIELDS[f]: n for f, n in c.execute("SELECT field, COUNT(*) FROM scope WHERE field IN (32,33) GROUP BY field")}},
        "watch": {"metadata_baselined": q("SELECT COUNT(*) FROM meta_fp WHERE deposited!='none'"),
                  "text_tier": q("SELECT COUNT(*) FROM scope WHERE oa_pdf IS NOT NULL"),
                  "text_fingerprinted": q("SELECT COUNT(*) FROM text_fp WHERE minhash IS NOT NULL"),
                  "history_compared": qs("SELECT COUNT(*) FROM cdx WHERE compared IS NOT NULL"),
                  "doi_records": qs("SELECT COUNT(*) FROM pw_handle WHERE state='ok'"),
                  "pages_baselined": qs("SELECT COUNT(*) FROM pw_page WHERE title_h IS NOT NULL"),
                  "pages_archived": qs("SELECT COUNT(*) FROM pw_page WHERE archived IS NOT NULL"),
                  "datasets": qs("SELECT COUNT(*) FROM pw_data WHERE state IS NOT NULL")},
        "review": {s: q(f"SELECT COUNT(*) FROM changes WHERE status='{s}' AND severity>=2")
                   for s in ("new", "in review", "approved", "rejected")} | {
                   "announced": q("SELECT COUNT(*) FROM changes WHERE status='announced'")},
        "notices": {"yearly": yearly, "monthly": monthly[-48:], "journals_12m": journals, "recent": recent,
                    "rate": rates(c, papers_by_year(c))},
        "retractions": safe("retractions", retraction_detail, c),
        "funders": safe("funders", funder_rates, c),
        "federal": safe("federal", federal, c),
        "prominent": safe("prominent", prominent, c),
        "vanishing": safe("vanishing", insights.vanishing, c),
        "publishers": safe("publishers", insights.publishers, c),
        "correction_content": safe("correction_content", insights.correction_content, c),
        "repeat_authors": safe("repeat_authors", insights.repeat_authors, c),
        "all_fields": PREV.get("all_fields") if wrong else safe("all_fields", all_fields, c),
    }
    if summary["funders"] and "adjusted" not in summary["funders"]:
        summary["funders"]["adjusted"] = safe("funders_adjusted", funders_adj.run, c, summary["funders"])
    import quiet
    safe("quiet", quiet.publish, c)
    flags = [{"doi": doi, "title": t, "journal": j, "where": KIND_LABEL.get(k, k), "detected": d[:10],
              "severity": sev, "summary": s, "detail": json.loads(det or "{}"), "evidence": json.loads(ev or "{}")}
             for doi, t, j, k, d, sev, s, det, ev in c.execute("""
        SELECT ch.doi, t.title, j.name, ch.kind, ch.detected, ch.severity, ch.summary, ch.detail, ch.evidence
        FROM changes ch LEFT JOIN scope sc ON sc.doi=ch.doi LEFT JOIN src j ON j.src=sc.src
        LEFT JOIN titles t ON t.doi=ch.doi WHERE ch.status='approved' ORDER BY ch.detected DESC""")]
    with open(os.path.join(SITE_DATA, "summary.json"), "w") as f:
        json.dump(summary, f, separators=(",", ":"))
    with open(os.path.join(SITE_DATA, "changes.json"), "w") as f:
        json.dump({"updated": now_iso(), "changes": flags}, f, separators=(",", ":"))
    log(f"publish: wrote summary ({summary['scope']['papers']} papers in scope) and {len(flags)} approved changes")


if __name__ == "__main__":
    run()
