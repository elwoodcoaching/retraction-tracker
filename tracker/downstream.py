"""Where retracted papers travelled before (and after) they were pulled.

For each retracted, withdrawn or removed paper in scope, most-cited first:

  1. Citation context (Semantic Scholar). The sentence each citing paper uses
     is sorted into:
       critical  - the sentence notes the retraction, fraud, failed
                   replications or errors (the citer is knocking it down);
       builds    - Semantic Scholar marks the citation as using the paper's
                   methods or results, or as highly influential;
       mentions  - background citation;
       no text   - Semantic Scholar has no sentence for this citation.
  2. Federal rules and notices (Federal Register): documents whose full text
     contains the paper's exact title or DOI.
  3. Court opinions (CourtListener): opinions quoting the exact title or DOI.
     Needs a free CourtListener API token in COURTLISTENER_TOKEN.
  4. Congressional hearings and reports (GovInfo): needs a free api.data.gov
     key in DATA_GOV_KEY.
  5. News (GDELT, 2017 on): articles quoting the exact title. Rate-limited to
     one request every 5 seconds, so only the most-cited papers are checked.

Policy, court and news matches are candidates until a person confirms the
document actually rests on the study; a passing mention is not reliance.
Titles shorter than five words are never searched, since they match too much.
"""
import json
import os
import re
import sys
import time
import urllib.parse

from common import Budget, db, get, log, now_iso

S2 = "https://api.semanticscholar.org/graph/v1/paper/DOI:{doi}/citations"
CRITICAL = re.compile(
    r"retract|withdrawn from|fabricat|falsif|\bfraud(ulent)?\b(?! detection)|misconduct|"
    r"fail(ed|ure|s)? to replicat|did not replicat|(could|can) ?not (be )?replicat|non-?replicab|"
    r"replication failure|discredit|has been (questioned|challenged|disputed)|been criticized", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS main.ctx(target TEXT, citer TEXT, year INTEGER, date TEXT, cls TEXT, intents TEXT,
    influential INTEGER, context TEXT, PRIMARY KEY(target, citer)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS main.ctx_done(target TEXT PRIMARY KEY, checked TEXT, n INTEGER) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS main.policy(target TEXT, source TEXT, url TEXT, title TEXT, date TEXT, who TEXT,
    matched TEXT, status TEXT DEFAULT 'candidate', PRIMARY KEY(target, source, url)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS main.policy_done(target TEXT, source TEXT, checked TEXT, n INTEGER,
    PRIMARY KEY(target, source)) WITHOUT ROWID;
"""


def clean_title(t):
    t = re.sub(r"^\s*(RETRACTED( ARTICLE)?|Retracted|REMOVED|WITHDRAWN|Retraction|Retraction Note)\s*:?\s*", "",
               t or "", flags=re.I)
    return re.sub(r"\s+", " ", t).strip().rstrip(".")


def searchable(title):
    return len(re.findall(r"\w+", title or "")) >= 5


def classify(contexts, intents, influential):
    if not contexts:
        return "no text"
    if any(CRITICAL.search(c or "") for c in contexts):
        return "critical"
    if any(i in ("methodology", "result") for i in (intents or [])):
        return "builds"
    return "mentions"


def contexts(c, doi, s2_key=None):
    out, offset = [], 0
    headers = {"x-api-key": s2_key} if s2_key else {}
    while True:
        d = get(S2.format(doi=urllib.parse.quote(doi, safe="/")),
                {"fields": "contexts,intents,isInfluential,externalIds,publicationDate,year,title",
                 "limit": "1000", "offset": str(offset)}, headers=headers, timeout=90, tries=6)
        if d is None:
            return None
        out += d.get("data") or []
        if d.get("next") is None or not d.get("data"):
            break
        offset = d["next"]
        time.sleep(1.1)
    rows = []
    for x in out:
        p = x.get("citingPaper") or {}
        ids = p.get("externalIds") or {}
        citer = (ids.get("DOI") or "").lower() or ("s2:" + (p.get("paperId") or ""))
        cls = classify(x.get("contexts"), x.get("intents"), x.get("isInfluential"))
        rows.append((doi, citer, p.get("year"), p.get("publicationDate"), cls, json.dumps(x.get("intents") or []),
                     int(bool(x.get("isInfluential"))), " | ".join(x.get("contexts") or [])[:4000]))
    c.executemany("INSERT OR REPLACE INTO ctx VALUES(?,?,?,?,?,?,?,?)", rows)
    c.execute("INSERT OR REPLACE INTO ctx_done VALUES(?,?,?)", (doi, now_iso(), len(rows)))
    c.commit()
    return len(rows)


def federal_register(title, doi):
    hits = {}
    for term, how in ((f'"{title}"', "title"), (f'"{doi}"', "doi")):
        d = get("https://www.federalregister.gov/api/v1/documents.json",
                {"conditions[term]": term, "per_page": "50",
                 "fields[]": ["title", "html_url", "publication_date", "agencies", "type"]}, timeout=60)
        if d is None:
            return None
        for r in d.get("results") or []:
            # research-misconduct findings (ORI) name the paper because it was faked, not because policy relied on it
            if re.search(r"findings? of research misconduct", r.get("title") or "", re.I):
                continue
            hits[r["html_url"]] = (r.get("title"), r.get("publication_date"),
                                   ", ".join(a.get("name", "") for a in r.get("agencies") or [] if a)[:200],
                                   how + " · " + (r.get("type") or ""))
    return hits


def courtlistener(title, doi, token):
    hits = {}
    for term, how in ((f'"{title}"', "title"), (f'"{doi}"', "doi")):
        d = get("https://www.courtlistener.com/api/rest/v4/search/", {"q": term, "type": "o"},
                headers={"Authorization": f"Token {token}"}, timeout=60)
        if d is None:
            return None
        for r in d.get("results") or []:
            url = "https://www.courtlistener.com" + (r.get("absolute_url") or "")
            hits[url] = (r.get("caseName"), (r.get("dateFiled") or "")[:10], r.get("court") or "", how)
    return hits


def govinfo(title, key):
    d = get("https://api.govinfo.gov/search", None, method="POST", timeout=60,
            body={"query": f'"{title}"', "pageSize": 50, "offsetMark": "*", "sorts": [{"field": "score", "sortOrder": "DESC"}]},
            headers={"X-Api-Key": key, "Content-Type": "application/json"})
    if d is None:
        return None
    return {r.get("resultLink") or r.get("packageId"): (r.get("title"), (r.get("dateIssued") or "")[:10],
                                                         r.get("collectionCode") or "", "title")
            for r in d.get("results") or []}


_last_gdelt = [0.0]
_gdelt_fail = [0]  # after 3 failures in a row, news is skipped for the rest of the run


def gdelt(title):
    wait = 5.5 - (time.time() - _last_gdelt[0])
    if wait > 0:
        time.sleep(wait)
    _last_gdelt[0] = time.time()
    d = get("https://api.gdeltproject.org/api/v2/doc/doc",
            {"query": f'"{title}"', "mode": "artlist", "format": "json", "maxrecords": "75",
             "startdatetime": "20170101000000", "sort": "datedesc"}, timeout=30, tries=2)
    if d is None:
        _gdelt_fail[0] += 1
        return None
    _gdelt_fail[0] = 0
    return {a["url"]: (a.get("title"), (a.get("seendate") or "")[:8], a.get("domain") or "", "title")
            for a in d.get("articles") or []}


def record(c, target, source, hits):
    for url, (t, dt, who, how) in hits.items():
        c.execute("INSERT OR IGNORE INTO policy(target,source,url,title,date,who,matched) VALUES(?,?,?,?,?,?,?)",
                  (target, source, url, (t or "")[:400], dt, who, how))
    c.execute("INSERT OR REPLACE INTO policy_done VALUES(?,?,?,?)", (target, source, now_iso(), len(hits)))
    c.commit()


def targets(c):
    """Retracted, withdrawn or removed papers in scope, most-cited first."""
    return c.execute("""SELECT x.doi, COALESCE(t.title,''), s.cites FROM (
        SELECT target_doi doi FROM notices WHERE kind IN ('Retraction','Withdrawal','Removal')
        UNION SELECT target_doi FROM rw WHERE nature='Retraction' UNION SELECT doi FROM retracted WHERE doi IS NOT NULL) x
        JOIN scope s ON s.doi=x.doi LEFT JOIN titles t ON t.doi=x.doi
        WHERE s.cites >= 15 ORDER BY s.cites DESC""").fetchall()


def run(minutes, news_top=60):
    c = db()
    c.executescript(SCHEMA)
    b = Budget(minutes)
    from common import ensure_titles
    rows = targets(c)
    ensure_titles(c, [r[0] for r in rows if not r[1]])
    rows = targets(c)
    month_ago = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 30 * 86400))
    s2_key = os.environ.get("S2_API_KEY")
    cl_token = os.environ.get("COURTLISTENER_TOKEN")
    gov_key = os.environ.get("DATA_GOV_KEY")
    for i, (doi, title, cites) in enumerate(rows):
        if not b.left():
            break
        done = c.execute("SELECT checked FROM ctx_done WHERE target=?", (doi,)).fetchone()
        if not done or done[0] < month_ago:
            contexts(c, doi, s2_key)
            time.sleep(0.3 if s2_key else 1.1)
        t = clean_title(title)
        if not searchable(t):
            continue
        srcs = [("federal_register", lambda: federal_register(t, doi))]
        if cl_token:
            srcs.append(("courtlistener", lambda: courtlistener(t, doi, cl_token)))
        if gov_key:
            srcs.append(("govinfo", lambda: govinfo(t, gov_key)))
        if i < news_top and _gdelt_fail[0] < 3:
            srcs.append(("gdelt", lambda: gdelt(t)))
        for name, fn in srcs:
            done = c.execute("SELECT checked FROM policy_done WHERE target=? AND source=?", (doi, name)).fetchone()
            if done and done[0] >= month_ago:
                continue
            hits = fn()
            if hits is not None:
                record(c, doi, name, hits)
    log("downstream: " + str(c.execute("SELECT cls, COUNT(*) FROM ctx GROUP BY cls").fetchall()) + " · " +
        str(c.execute("SELECT source, COUNT(*) FROM policy GROUP BY source").fetchall()))


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 30)
