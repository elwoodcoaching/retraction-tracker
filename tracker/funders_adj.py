"""Funder rates compared like with like.

A raw rate can single out a funder just for what it funds: retractions run far
higher in some countries, in some years (the paper-mill wave of 2019-2023) and
in some fields. So each funder's papers are compared with what papers of the
same field, period and country usually see (indirect standardization):

    expected retractions = sum over field x period of
        (funder's papers there) x (average rate of the countries its papers come from, there)

A paper with authors in two countries counts in both, for the funder and for
the base alike. Corrections are standardized by field and period only, since
the tracker counts them from its own notices and their countries aren't stored.

The adjusted ratio says how far a funder sits above papers like its own. A
funder that stays well above 1 after adjustment is the stronger signal.
"""
import concurrent.futures as cf
import datetime
import json
import math

from common import SCOPE_FILTER, kv_get, kv_set, log, openalex, today

BASE = "primary_topic.field.id:{f},type:article,has_doi:true,publication_year:{y}"
FIELDS = (33, 32)
PERIODS = ("2005-2014", "2015-2019", "2020-2025")
STRATA = [(f, y) for f in FIELDS for y in PERIODS]


def _by_country(extra, f, y):
    d = openalex("works", filter=BASE.format(f=f, y=y) + extra, group_by="authorships.countries",
                 **{"per-page": "200"})
    if not d:
        return None
    return d["meta"]["count"], {g["key"].rsplit("/", 1)[-1]: g["count"] for g in d["group_by"]}


def _poisson_sf(k, lam):
    if k <= 0:
        return 1.0
    term = math.exp(-lam)
    cdf = term
    for i in range(1, k):
        term *= lam / i
        cdf += term
    return max(0.0, 1.0 - cdf)


def _bh(rows):
    rows = sorted(rows, key=lambda r: r["p"])
    m, prev = len(rows), 1.0
    for i in range(m - 1, -1, -1):
        prev = min(prev, rows[i]["p"] * m / (i + 1))
        rows[i]["q"] = prev
    return rows


def _period(y):
    return PERIODS[0] if y <= 2014 else PERIODS[1] if y <= 2019 else PERIODS[2]


def run(c, raw, workers=4):
    """raw: the output of publish.funder_rates (names, paper and retraction counts)."""
    cached = kv_get(c, "funder_adj")
    if cached and cached.get("on", "") >= (datetime.date.today() - datetime.timedelta(days=7)).isoformat():
        return cached["data"]
    # Base: funded papers, and retracted funded papers, by stratum and country.
    base = {}
    for f, y in STRATA:
        a = _by_country(",funders.id:!null", f, y)
        r = _by_country(",funders.id:!null,is_retracted:true", f, y)
        if not (a and r):
            return (cached or {}).get("data")
        base[(f, y)] = {"n": a[0], "rate": {cc: r[1].get(cc, 0) / n for cc, n in a[1].items() if n}}
    # Funder ids: from the raw table's OpenAlex lookup (names -> ids kept in kv by funder_rates).
    ids = kv_get(c, "funder_ids", {})
    todo = [(fid, f, y) for fid in ids for f, y in STRATA]
    got = {}
    with cf.ThreadPoolExecutor(workers) as ex:
        for (fid, f, y), res in zip(todo, ex.map(lambda t: _by_country(f",funders.id:{t[0]}", t[1], t[2]), todo)):
            got[(fid, f, y)] = res
    # Corrections by stratum: the tracker's own notices, with funders taken from OpenAlex
    # (oa_funders), the same source as the paper counts they are divided by. Mixing in
    # Crossref funder records here would inflate funders whose grantees deposit them.
    corr = {}
    corr_any = {}
    for doi, fids, yr, fld in c.execute("""SELECT o.doi, o.ids, s.year, s.field FROM oa_funders o
            JOIN scope s ON s.doi=o.doi
            WHERE EXISTS(SELECT 1 FROM notices n WHERE n.target_doi=o.doi AND n.kind='Correction')"""):
        fids = json.loads(fids or "[]")
        if not fids or not yr or fld not in FIELDS:
            continue
        st = (fld, _period(yr))
        corr_any[st] = corr_any.get(st, 0) + 1
        for f_id in set(fids):
            corr[(f_id, st)] = corr.get((f_id, st), 0) + 1
    ret_rows, cor_rows = [], []
    by_name = {r["funder"]: r for r in raw["retractions"]}
    cor_by_name = {r["funder"]: r for r in raw["corrections"]}
    for fid, meta in ids.items():
        name, cid = meta["name"], meta.get("crossref")
        exp_r = exp_c = 0.0
        n_tot, ok, obs_c = 0, True, 0
        for f, y in STRATA:
            res = got.get((fid, f, y))
            if res is None:
                ok = False
                break
            n_s, by_c = res
            n_tot += n_s
            w = sum(by_c.values())
            if w and n_s:
                rate = sum(by_c[cc] * base[(f, y)]["rate"].get(cc, 0.0) for cc in by_c) / w
                exp_r += n_s * rate
            if n_s:
                st = (f, y)
                exp_c += n_s * corr_any.get(st, 0) / base[st]["n"]
                obs_c += corr.get((fid, st), 0)
        if not ok or n_tot < 2000:
            continue
        r = by_name.get(name)
        if r and exp_r > 0:
            k = r["count"]
            ret_rows.append({"funder": name, "country": r.get("country"), "papers": r["papers"], "count": k,
                             "expected": round(exp_r, 1), "raw_ratio": r["ratio"],
                             "ratio": round(k / exp_r, 2), "p": _poisson_sf(k, exp_r)})
        rc = cor_by_name.get(name)
        if rc and exp_c > 0:
            cor_rows.append({"funder": name, "country": rc.get("country"), "papers": rc["papers"], "count": obs_c,
                             "expected": round(exp_c, 1), "raw_ratio": rc["ratio"],
                             "ratio": round(obs_c / exp_c, 2), "p": _poisson_sf(obs_c, exp_c)})
    out = {}
    for key, rows in (("retractions", ret_rows), ("corrections", cor_rows)):
        rows = sorted(_bh(rows), key=lambda r: -r["ratio"])
        for r in rows:
            r["flag"] = r["q"] < 0.01 and r["ratio"] >= 1.5
            r["q"] = float(f"{r['q']:.2g}")
            del r["p"]
        out[key] = rows
    log(f"funders_adj: {len(ret_rows)} retraction rows, {len(cor_rows)} correction rows")
    kv_set(c, "funder_adj", {"on": today(), "data": out})
    return out
