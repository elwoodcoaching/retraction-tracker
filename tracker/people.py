"""Authors with more than one retraction, and the rest of their work.

Problems cluster around people. This step finds authors with two or more
retracted papers in scope, then puts their other papers at the front of the
quiet-edit checks (textwatch, history and page checks), since that is where a
clean-up would happen.

OpenAlex sometimes merges different people who share a name into one profile.
So a repeat is "confirmed" only when the retracted papers also share a
co-author or an institution; only confirmed repeats are shown on the site.
Unconfirmed ones still raise the priority of their papers, which costs nothing
if they turn out to be two people.
"""
import concurrent.futures as cf
import itertools
import json
import sys

from common import FIELDS, SCOPE_FILTER, Budget, db, log, norm_doi, now_iso, openalex, src_id


def _works(chunk):
    return openalex("works", filter="doi:" + "|".join(chunk), select="doi,authorships", **{"per-page": "50"})


def _author_works(aid):
    out, page = [], 1
    while len(out) < 2000:
        d = openalex("works", filter=f"author.id:{aid},{SCOPE_FILTER}", page=str(page),
                     select="doi,cited_by_count,publication_year,primary_topic,primary_location,best_oa_location",
                     **{"per-page": "200"})
        if not d:
            break
        res = d.get("results", [])
        out += res
        if len(res) < 200:
            break
        page += 1
    return aid, out


def retracted(c):
    return [r[0] for r in c.execute("""SELECT DISTINCT d FROM (
        SELECT target_doi d FROM notices WHERE kind IN ('Retraction','Withdrawal','Removal')
        UNION SELECT target_doi FROM rw WHERE nature='Retraction' UNION SELECT doi FROM retracted WHERE doi IS NOT NULL) x JOIN scope s ON s.doi=x.d""")]


def run(minutes, workers=4):
    c = db()
    c.execute("""CREATE TABLE IF NOT EXISTS main.repeat_authors(id TEXT PRIMARY KEY, name TEXT, n INTEGER,
                 confirmed INTEGER, dois TEXT, queued TEXT) WITHOUT ROWID""")
    c.execute("CREATE TABLE IF NOT EXISTS main.priority(doi TEXT PRIMARY KEY, score REAL, why TEXT) WITHOUT ROWID")
    b = Budget(minutes)
    dois = retracted(c)
    by_author, names, paper = {}, {}, {}
    chunks = [dois[i:i + 50] for i in range(0, len(dois), 50)]
    with cf.ThreadPoolExecutor(workers) as ex:
        for d in ex.map(_works, chunks):
            for w in (d or {}).get("results", []):
                doi = norm_doi(w.get("doi"))
                aus, insts = [], set()
                for a in w.get("authorships") or []:
                    aid = ((a.get("author") or {}).get("id") or "").rsplit("/", 1)[-1]
                    if not aid:
                        continue
                    aus.append(aid)
                    names[aid] = (a.get("author") or {}).get("display_name")
                    insts |= {i["id"] for i in a.get("institutions") or [] if i.get("id")}
                paper[doi] = (set(aus), insts)
                for aid in aus:
                    by_author.setdefault(aid, set()).add(doi)
    rows = []
    for aid, ds in by_author.items():
        if len(ds) < 2:
            continue
        confirmed = 0
        for d1, d2 in itertools.combinations(sorted(ds), 2):
            a1, i1 = paper[d1]
            a2, i2 = paper[d2]
            if (a1 & a2) - {aid} or (i1 & i2):
                confirmed = 1
                break
        rows.append((aid, names.get(aid), len(ds), confirmed, json.dumps(sorted(ds))))
    for r in rows:
        c.execute("""INSERT INTO repeat_authors(id,name,n,confirmed,dois) VALUES(?,?,?,?,?)
                     ON CONFLICT(id) DO UPDATE SET name=excluded.name, n=excluded.n,
                     confirmed=excluded.confirmed, dois=excluded.dois""", r)
    c.commit()
    log(f"people: {len(rows)} authors with 2+ retractions ({sum(r[3] for r in rows)} confirmed)")
    # Queue the rest of their work, most-retracted authors first; refresh monthly.
    todo = [r[0] for r in c.execute("""SELECT id FROM repeat_authors
        WHERE queued IS NULL OR queued < date('now','-30 day') ORDER BY n DESC""")]
    queued = 0
    with cf.ThreadPoolExecutor(workers) as ex:
        for i in range(0, len(todo), workers * 5):
            if not b.left():
                break
            for aid, works in ex.map(_author_works, todo[i:i + workers * 5]):
                n = c.execute("SELECT n FROM repeat_authors WHERE id=?", (aid,)).fetchone()[0]
                gone = set(json.loads(c.execute("SELECT dois FROM repeat_authors WHERE id=?", (aid,)).fetchone()[0]))
                for w in works:
                    doi = norm_doi(w.get("doi"))
                    if not doi or doi in gone:
                        continue
                    pt = w.get("primary_topic") or {}
                    field = int(str((pt.get("field") or {}).get("id", "0")).rsplit("/", 1)[-1] or 0)
                    if field not in FIELDS:
                        continue
                    pdf = (w.get("best_oa_location") or {}).get("pdf_url")
                    sid = src_id(c, (w.get("primary_location") or {}).get("source"))
                    c.execute("INSERT OR IGNORE INTO scope(doi,field,year,cites,src,oa_pdf) VALUES(?,?,?,?,?,?)",
                              (doi, field, w.get("publication_year"), w.get("cited_by_count") or 0, sid, pdf))
                    if pdf:
                        c.execute("UPDATE scope SET oa_pdf=? WHERE doi=? AND oa_pdf IS NULL", (pdf, doi))
                    c.execute("""INSERT INTO priority VALUES(?,?,?) ON CONFLICT(doi) DO UPDATE
                                 SET score=MAX(score, excluded.score), why=excluded.why""",
                              (doi, float(n), f"co-author has {n} retractions"))
                    queued += 1
                c.execute("UPDATE repeat_authors SET queued=? WHERE id=?", (now_iso(), aid))
            c.commit()
    log(f"people: {queued} papers by repeat-retraction authors queued for quiet-edit checks")


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 20)
