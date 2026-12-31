"""Dataset watch: research data that disappears or changes, above all after a repository outage.

Two checks:
  1. Harvard Dataverse, dataset by dataset. The starting list (seed/harvard-dataverse-2026-12-26.csv.gz) was
     taken from OpenAlex while the site was offline, so it does not depend on Harvard. It holds the most-cited
     datasets; the rest are added from OpenAlex over the next runs (this needs the OPENALEX_API_KEY secret).
     When the site answers,
     each dataset's version, release date and file checksums are read from its public API, most cited first.
       * gone or deaccessioned: on the list, but not there on two checks a week apart
       * files changed: the same file name now has different contents from the version before, in a version
         released after the outage began, or from what we recorded last time
  2. The DOI register (DataCite) for several repositories. A full roll of each is taken in turn; a dataset DOI
     that was on an earlier roll and is gone from two later ones is a candidate.

An outage is never counted as a removal: a site that is down or blocking ends the check for the day, and if an
unusual share of datasets look missing at once, nothing is counted. Candidates go to the private review queue.
Only counts are published (data/integrity/datasets.json), with a checksum of the starting list.
"""
import csv
import datetime
import gzip
import hashlib
import json
import os
import sqlite3
import time
import urllib.parse

import common
from common import Budget, log, now_iso

HERE = os.path.dirname(os.path.abspath(__file__))
SEED = os.environ.get("DW_SEED", os.path.join(HERE, "seed", "harvard-dataverse-2026-12-26.csv.gz"))
OUT = os.environ.get("DW_OUT", os.path.join(HERE, "..", "data", "integrity", "datasets.json"))
DV = os.environ.get("DW_DATAVERSE", "https://dataverse.harvard.edu")
DC = os.environ.get("DW_DATACITE", "https://api.datacite.org")
OUTAGE = "2026-12-22"
PREFIX = {"10.7910": "Harvard Dataverse", "10.3886": "ICPSR", "10.5061": "Dryad", "10.17632": "Mendeley Data",
          "10.17605": "OSF"}
GAP_DAYS = 7
RECHECK_DAYS = 30
MAX_MISSING = 0.2

SCHEMA = """
CREATE TABLE IF NOT EXISTS dv(doi TEXT PRIMARY KEY, title TEXT, cites INTEGER, checked TEXT, state TEXT, version TEXT,
  released TEXT, files TEXT, strikes INTEGER DEFAULT 0, last_strike TEXT) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS dv_due ON dv(checked, cites);
CREATE TABLE IF NOT EXISTS reg(doi TEXT PRIMARY KEY, prefix TEXT, first_roll INTEGER, last_roll INTEGER, updated TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
"""


def conn():
    d = sqlite3.connect(os.path.join(common.STATE_DIR, "datasets.sqlite"), timeout=60)
    d.executescript(SCHEMA)
    if os.path.exists(SEED) and not d.execute("SELECT 1 FROM kv WHERE k='seeded'").fetchone():
        with gzip.open(SEED, "rt", encoding="utf-8", newline="") as f:
            d.executemany("INSERT OR IGNORE INTO dv(doi,title,cites) VALUES(?,?,?)",
                          ((r["doi"], r["title"], int(r["cited_by"] or 0)) for r in csv.DictReader(f)))
        d.execute("INSERT INTO kv VALUES('seeded',?)", (now_iso(),))
        d.commit()
    return d


def kget(d, k, default=None):
    r = d.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else default


def kset(d, k, v):
    d.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, json.dumps(v)))


def fetch(url):
    """(state, json). state: ok / missing / down. Anything but a clear answer is 'down'."""
    import pagewatch
    st, code, _, body = pagewatch.http(url, accept="application/json", timeout=40, max_bytes=20_000_000)
    if st not in ("ok", "missing"):
        return "down", None
    try:
        j = json.loads(body)
    except Exception:
        return "down", None   # a status page or robot check, not the API
    return ("missing" if st == "missing" else "ok"), j


def filemap(ver):
    out = {}
    for f in ver.get("files") or []:
        df = f.get("dataFile") or {}
        ck = (df.get("checksum") or {}).get("value") or df.get("md5")
        if ck:
            out[f"{f.get('directoryLabel') or ''}/{f.get('label') or df.get('filename') or ''}"] = ck
    return out


def read_dataset(doi):
    q = urllib.parse.quote(f"doi:{doi.upper()}", safe=":/")
    st, j = fetch(f"{DV}/api/datasets/:persistentId/?persistentId={q}")
    if st == "missing":
        return ("missing", None) if (j or {}).get("status") == "ERROR" else ("down", None)
    if st != "ok" or j.get("status") != "OK":
        return "down", None
    v = (j.get("data") or {}).get("latestVersion") or {}
    if (v.get("versionState") or "").upper() == "DEACCESSIONED":
        return "missing", None
    return "ok", {"version": f"{v.get('versionNumber')}.{v.get('versionMinorNumber')}",
                  "released": (v.get("releaseTime") or v.get("publicationDate") or "")[:10], "files": filemap(v), "q": q}


def before(info):
    """File checksums in the version before this one, from the repository's own history."""
    st, j = fetch(f"{DV}/api/datasets/:persistentId/versions?persistentId={info['q']}")
    vs = (j or {}).get("data") if st == "ok" else None
    return filemap(vs[1]) if isinstance(vs, list) and len(vs) > 1 else {}


def run_dataverse(c, d, b):
    import pagewatch
    cut = datetime.datetime.utcnow() - datetime.timedelta(days=RECHECK_DAYS)
    gap = datetime.datetime.utcnow() - datetime.timedelta(days=GAP_DAYS)
    todo = d.execute("""SELECT doi,title,version,files,strikes,last_strike,state FROM dv
        WHERE checked IS NULL OR (strikes>0 AND state!='gone' AND last_strike<?) OR (strikes=0 AND checked<?)
        ORDER BY strikes DESC, checked IS NOT NULL, cites DESC LIMIT 6000""", (gap.isoformat(), cut.isoformat())).fetchall()
    down = ok = 0
    missing = []
    for doi, title, pver, pfiles, strikes, last, pstate in todo:
        if not b.left():
            break
        st, info = read_dataset(doi)
        if st == "down":
            down += 1
            if down >= 5:
                log("datawatch: Harvard Dataverse is not answering; nothing counted, will retry next run")
                break
            continue
        down = 0
        if st == "missing":
            missing.append((doi, title, strikes, last))
            continue
        ok += 1
        now, was = now_iso(), json.loads(pfiles) if pfiles else None
        src = "our earlier check"
        if was is None and info["released"] >= OUTAGE:
            was, src = before(info), "the version before the outage"
        swapped = sorted(k for k, v in info["files"].items() if (was or {}).get(k) not in (None, v))
        if swapped:
            pagewatch.log_change(c, doi, "data", 2, "Files replaced in a public dataset",
                                 {"title": title, "compared_with": src, "version_now": info["version"],
                                  "version_before": pver, "released": info["released"], "files": swapped[:20]},
                                 {"doi_link": f"https://doi.org/{doi}"}, f"dv-files:{info['version']}")
        d.execute("""UPDATE dv SET checked=?,state='ok',version=?,released=?,files=?,strikes=0,last_strike=NULL WHERE doi=?""",
                  (now, info["version"], info["released"], json.dumps(info["files"]), doi))
        if ok % 50 == 0:
            d.commit()
            c.commit()
        time.sleep(0.3)
    looked = ok + len(missing)
    if looked >= 20 and len(missing) / looked > MAX_MISSING:
        # too many at once: more likely a partial restore than hundreds of separate removals
        log(f"datawatch: {len(missing)} of {looked} look missing at once; held, not counted")
        kset(d, "held", {"on": now_iso()[:10], "missing": len(missing), "looked": looked})
    elif looked:
        d.execute("DELETE FROM kv WHERE k='held'")
        for doi, title, strikes, last in missing:
            now, n = now_iso(), (strikes or 0) + 1
            d.execute("UPDATE dv SET checked=?,strikes=?,last_strike=?,state=? WHERE doi=?",
                      (now, n, now, "gone" if n >= 2 else "missing-once", doi))
            if n >= 2:
                pagewatch.log_change(c, doi, "data", 3, "Dataset on our outage list is gone",
                                     {"title": title, "checks": n, "first_missing": last,
                                      "check_first": "It may have been withdrawn before the outage. Look for an earlier archived copy."},
                                     {"doi_link": f"https://doi.org/{doi}"}, "dv-gone")
    d.commit()
    c.commit()
    log(f"datawatch: Dataverse read {ok}, missing {len(missing)}")


def extend_list(d, b):
    """Add every other Harvard dataset OpenAlex knows about. Resumes where it stopped; done once."""
    s = kget(d, "list") or {"cursor": "*", "seen": 0}
    if not s["cursor"] or not os.environ.get("OPENALEX_API_KEY"):
        return
    while s["cursor"] and b.left(10):
        j = common.openalex("works", **{"filter": "doi_starts_with:10.7910/,type:dataset", "per-page": 200,
                                        "cursor": s["cursor"], "select": "doi,title,cited_by_count"})
        if not j or "results" not in j:
            break
        for w in j["results"]:
            doi = common.norm_doi(w.get("doi")) or ""
            if doi.count("/") == 2:            # a third slash means a single file inside a dataset
                d.execute("INSERT OR IGNORE INTO dv(doi,title,cites) VALUES(?,?,?)",
                          (doi, " ".join((w.get("title") or "").split())[:300], w.get("cited_by_count") or 0))
        s = {"cursor": (j.get("meta") or {}).get("next_cursor") if j["results"] else None,
             "seen": s["seen"] + len(j["results"]), "on": now_iso()}
        kset(d, "list", s)
        d.commit()
    log(f"datawatch: list of Harvard datasets {'complete' if not s['cursor'] else 'in progress'}, {s['seen']} read")


def run_register(c, d, b):
    """One resumable roll per repository. Compared only once a roll is complete."""
    import pagewatch
    order = kget(d, "order") or list(PREFIX)
    while order and b.left(20):
        pre = order[0]
        last = kget(d, f"done:{pre}")
        if last and (datetime.date.today() - datetime.date.fromisoformat(last["on"])).days < GAP_DAYS:
            break                              # every repository was rolled this week
        s = kget(d, f"roll:{pre}") or {"n": 1, "next": None, "seen": 0}
        url = s["next"] or (f"{DC}/dois?prefix={pre}&page%5Bcursor%5D=1&page%5Bsize%5D=1000"
                            f"&fields%5Bdois%5D=doi,updated")
        while url and b.left(20):
            j = None
            for _ in range(3):
                st, _, _, body = big(url)
                if st == "ok":
                    try:
                        j = json.loads(body)
                    except ValueError:                # a robot check or half an answer
                        j = None
                    if isinstance(j, dict) and (j.get("data") or s["seen"]):
                        break
                    j = None                          # an empty first page is a broken register, not an empty one
                time.sleep(5)
            if j is None:
                s["fails"] = s.get("fails", 0) + 1
                if s["fails"] >= 3:           # an expired cursor: start this roll again
                    s.update(next=None, seen=0, fails=0)
                    d.execute("UPDATE reg SET last_roll=? WHERE prefix=? AND last_roll=?", (s["n"] - 1, pre, s["n"]))
                kset(d, f"roll:{pre}", s)
                d.commit()
                return
            rows = [(x["id"].lower(), pre, s["n"], s["n"], (x.get("attributes") or {}).get("updated")) for x in j.get("data") or []]
            d.executemany("""INSERT INTO reg VALUES(?,?,?,?,?) ON CONFLICT(doi) DO UPDATE SET last_roll=excluded.last_roll,
                             updated=excluded.updated""", rows)
            url = ((j.get("links") or {}).get("next") if rows else None)
            s.update(next=url, seen=s["seen"] + len(rows), fails=0)
            kset(d, f"roll:{pre}", s)
            d.commit()
        if url:
            break
        if s["seen"]:
            n = s["n"]
            total = d.execute("SELECT COUNT(*) FROM reg WHERE prefix=?", (pre,)).fetchone()[0]
            gone = [r[0] for r in d.execute("SELECT doi FROM reg WHERE prefix=? AND last_roll=?", (pre, n - 2))] if n > 2 else []
            if gone and len(gone) / total <= 0.01:
                for doi in gone[:200]:
                    if not b.left(20):
                        break
                    st, _, _, _ = big(f"{DC}/dois/{urllib.parse.quote(doi, safe='/')}")
                    if st == "missing":
                        pagewatch.log_change(c, doi, "data", 3, f"Dataset DOI no longer listed ({PREFIX[pre]})",
                                             {"rolls_missing": 2}, {"doi_link": f"https://doi.org/{doi}"}, "dc-gone")
            kset(d, f"done:{pre}", {"on": now_iso()[:10], "listed": s["seen"], "rolls": n})
            kset(d, f"roll:{pre}", {"n": n + 1, "next": None, "seen": 0})
        order = order[1:] + [pre]
        kset(d, "order", order)
        d.commit()
    c.commit()


def big(url):
    """Like pagewatch.http, without its page-size cap (a register page of 1,000 records is large)."""
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/vnd.api+json",
                "User-Agent": "AsturiasProject-DatasetWatch (https://asturiasproject.com)"}), timeout=90) as r:
            return "ok", r.status, r.geturl(), r.read()
    except urllib.error.HTTPError as e:
        return ("missing" if e.code in (404, 410) else "down"), e.code, url, b""
    except Exception:
        return "down", None, url, b""


def publish(c, d):
    q = lambda s: d.execute(s).fetchone()[0]
    out = {"updated": now_iso(), "harvard": {
        "listed": q("SELECT COUNT(*) FROM dv"), "list_complete": bool(kget(d, "list")) and not kget(d, "list")["cursor"], "read_since_outage": q("SELECT COUNT(*) FROM dv WHERE state='ok'"),
        "missing_once": q("SELECT COUNT(*) FROM dv WHERE state='missing-once'"),
        "gone": q("SELECT COUNT(*) FROM dv WHERE state='gone'"), "held": kget(d, "held"),
        "list_sha256": hashlib.sha256(open(SEED, "rb").read()).hexdigest() if os.path.exists(SEED) else None},
        "register": {PREFIX[p]: kget(d, f"done:{p}") for p in PREFIX}}
    os.makedirs(os.path.dirname(os.path.abspath(OUT)), exist_ok=True)
    json.dump(out, open(OUT, "w"), indent=1)


def run(c, minutes):
    d = conn()
    try:
        end = time.time() + 60 * minutes
        # Harvard has its own job now (harvardwatch.py), so the time goes to the register of the other repositories
        if os.environ.get("DW_HARVARD"):
            extend_list(d, Budget(minutes * 0.7))
            run_dataverse(c, d, Budget(max(0.5, (end - time.time()) / 60 * 0.6)))
        run_register(c, d, Budget(max(0.5, (end - time.time()) / 60)))
    finally:
        publish(c, d)
        d.commit()
        d.close()
