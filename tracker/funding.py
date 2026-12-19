"""Who paid for the research that was later corrected or retracted.

For every paper in scope with a correction or retraction, read the funders
from two sources and merge them:
  * Crossref: what the publisher deposited (Funder Registry IDs, award numbers);
  * OpenAlex: funders and award numbers, which it also reads from papers'
    acknowledgements, so it finds funding many publishers never deposit.
US federal funders are mapped to their agency using federal_funders.json
(each agency's Funder Registry ID and all of its sub-agencies).
"""
import json
import os
import sys

from common import Budget, crossref, db, kv_get, kv_set, log, norm_doi, now_iso, openalex

HERE = os.path.dirname(os.path.abspath(__file__))
FEDERAL = json.load(open(os.path.join(HERE, "federal_funders.json")))


def agencies(funders):
    out = []
    for f in funders or []:
        fid = (f.get("DOI") or "").rsplit("/", 1)[-1]
        if fid in FEDERAL and FEDERAL[fid] not in out:
            out.append(FEDERAL[fid])
    return out


def _oa_to_crossref(c, oa_ids):
    """OpenAlex funder id -> Funder Registry id, cached."""
    m = kv_get(c, "oa2cr", {})
    need = [i for i in dict.fromkeys(oa_ids) if i not in m]
    for i in range(0, len(need), 50):
        d = openalex("funders", filter="openalex_id:" + "|".join(need[i:i + 50]), select="id,ids", **{"per-page": "50"})
        if d is None:
            continue  # lookup failed: ask again next time rather than caching "no id"
        for f in d.get("results", []):
            cr = (f.get("ids") or {}).get("crossref")
            m[f["id"].rsplit("/", 1)[-1]] = str(cr).rsplit("/", 1)[-1] if cr else None
        for x in need[i:i + 50]:
            m.setdefault(x, None)
    kv_set(c, "oa2cr", m)
    return m


def openalex_pass(c, b):
    have = {r[1] for r in c.execute("PRAGMA table_info(funding)")}
    if "oa_checked" not in have:
        c.execute("ALTER TABLE funding ADD COLUMN oa_checked TEXT")
    todo = [r[0] for r in c.execute("SELECT doi FROM funding WHERE oa_checked IS NULL")]
    log(f"funding: {len(todo)} papers to check in OpenAlex")
    import concurrent.futures as cf
    chunks = [todo[i:i + 50] for i in range(0, len(todo), 50)]
    fetch = lambda ch: (ch, openalex("works", filter="doi:" + "|".join(ch), select="doi,funders,awards",
                                     **{"per-page": "50"}))
    ex = cf.ThreadPoolExecutor(4)
    for chunk, d in ex.map(fetch, chunks):
        if not b.left():
            break
        if d is None:
            continue
        works = {norm_doi(w.get("doi")): w for w in d.get("results", [])}
        # OpenAlex's own funder ids per paper: the like-for-like funder comparison counts
        # corrections from these, so numerator and paper counts come from one source.
        c.execute("CREATE TABLE IF NOT EXISTS main.oa_funders(doi TEXT PRIMARY KEY, ids TEXT) WITHOUT ROWID")
        for wd, w in works.items():
            c.execute("INSERT OR REPLACE INTO oa_funders VALUES(?,?)",
                      (wd, json.dumps([f["id"].rsplit("/", 1)[-1] for f in w.get("funders") or []])))
        ids = [f["id"].rsplit("/", 1)[-1] for w in works.values() for f in w.get("funders") or []]
        m = _oa_to_crossref(c, ids)
        for doi in chunk:
            row = c.execute("SELECT funders, federal FROM funding WHERE doi=?", (doi,)).fetchone()
            fs, fed = json.loads(row[0] or "[]"), json.loads(row[1] or "[]")
            w = works.get(doi) or {}
            awards = {}
            for a in w.get("awards") or []:
                awards.setdefault((a.get("funder_id") or "").rsplit("/", 1)[-1], []).append(a.get("funder_award_id"))
            known = {f.get("id") for f in fs}
            for f in w.get("funders") or []:
                oid = f["id"].rsplit("/", 1)[-1]
                cid = m.get(oid)
                if cid and cid in known:
                    continue
                fs.append({"name": f.get("display_name"), "id": cid, "award": [x for x in awards.get(oid, []) if x][:6],
                           "via": "openalex"})
                known.add(cid)
                # OpenAlex reads funders from acknowledgement text and sometimes maps a foreign
                # "National Science Foundation" (Swiss, Dutch, Chinese) to the US one. An
                # OpenAlex-only link counts as federal funding only with an award number.
                if cid in FEDERAL and FEDERAL[cid] not in fed and fs[-1]["award"]:
                    fed.append(FEDERAL[cid])
            c.execute("UPDATE funding SET funders=?, federal=?, oa_checked=? WHERE doi=?",
                      (json.dumps(fs), json.dumps(fed), now_iso(), doi))
        c.commit()
    ex.shutdown(wait=False, cancel_futures=True)


def run(minutes):
    c = db()
    c.execute("""CREATE TABLE IF NOT EXISTS main.funding(doi TEXT PRIMARY KEY, checked TEXT,
                 funders TEXT, federal TEXT) WITHOUT ROWID""")
    b = Budget(minutes)
    todo = [r[0] for r in c.execute("""SELECT DISTINCT d FROM (
            SELECT target_doi d FROM notices UNION SELECT target_doi FROM rw) x
        JOIN scope s ON s.doi=x.d WHERE x.d NOT IN (SELECT doi FROM funding)""")]
    log(f"funding: {len(todo)} corrected or retracted papers to look up")
    n = 0
    for i in range(0, len(todo), 100):
        if not b.left():
            break
        chunk = todo[i:i + 100]
        d = crossref("works", filter=",".join("doi:" + x for x in chunk), rows="100", select="DOI,funder")
        if not d:
            continue
        got = {}
        for it in d["message"].get("items", []):
            fs = [{"name": f.get("name"), "id": (f.get("DOI") or "").rsplit("/", 1)[-1] or None,
                   "award": (f.get("award") or [])[:6]} for f in it.get("funder") or []]
            got[norm_doi(it["DOI"])] = (fs, agencies(it.get("funder")))
        for doi in chunk:
            fs, ag = got.get(doi, ([], []))
            c.execute("INSERT OR REPLACE INTO funding VALUES(?,?,?,?)", (doi, now_iso(), json.dumps(fs), json.dumps(ag)))
        c.commit()
        n += len(chunk)
    log(f"funding: looked up {n}")
    openalex_pass(c, b)


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 20)
