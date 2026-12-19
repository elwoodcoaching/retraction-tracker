"""Flag prominent papers and people among corrections, retractions and
flagged changes, so the well-known cases surface first.

A paper counts as prominent if it is highly cited (250+ citations), or if it
has 100+ citations and an author with an h-index of 60 or more. The citation
floor guards against OpenAlex author profiles that merge different people
with the same name, which inflates some h-indexes.
"""
import concurrent.futures as cf
import json
import sys

from common import Budget, db, log, norm_doi, now_iso, openalex

PAPER_CITES = 250
AUTHOR_H = 60
AUTHOR_MIN_CITES = 100


def _works(chunk):
    return openalex("works", filter="doi:" + "|".join(chunk),
                    select="doi,cited_by_count,authorships", **{"per-page": "50"})


def _authors(chunk):
    return openalex("authors", filter="openalex_id:" + "|".join(chunk),
                    select="id,display_name,summary_stats,cited_by_count", **{"per-page": "50"})


def run(minutes, workers=4):
    c = db()
    c.execute("""CREATE TABLE IF NOT EXISTS main.prominence(doi TEXT PRIMARY KEY, checked TEXT, cites INTEGER,
                 authors TEXT, top_author TEXT, top_h INTEGER, prominent INTEGER) WITHOUT ROWID""")
    c.execute("CREATE TABLE IF NOT EXISTS main.author_h(id TEXT PRIMARY KEY, name TEXT, h INTEGER, cites INTEGER) WITHOUT ROWID")
    b = Budget(minutes)
    todo = [r[0] for r in c.execute("""SELECT DISTINCT d FROM (
            SELECT target_doi d FROM notices UNION SELECT target_doi FROM rw UNION SELECT doi FROM changes) x
        JOIN scope s ON s.doi=x.d WHERE x.d NOT IN (SELECT doi FROM prominence)""")]
    log(f"prominence: {len(todo)} papers to check")
    chunks = [todo[i:i + 50] for i in range(0, len(todo), 50)]
    with cf.ThreadPoolExecutor(workers) as ex:
        for start in range(0, len(chunks), workers * 10):
            if not b.left():
                break
            works = {}
            for d in ex.map(_works, chunks[start:start + workers * 10]):
                for w in (d or {}).get("results", []):
                    works[norm_doi(w.get("doi"))] = w
            aids = {a["author"]["id"].rsplit("/", 1)[-1] for w in works.values()
                    for a in (w.get("authorships") or [])[:20] if (a.get("author") or {}).get("id")}
            need = [a for a in aids if not c.execute("SELECT 1 FROM author_h WHERE id=?", (a,)).fetchone()]
            for d in ex.map(_authors, [need[i:i + 50] for i in range(0, len(need), 50)]):
                for a in (d or {}).get("results", []):
                    c.execute("INSERT OR REPLACE INTO author_h VALUES(?,?,?,?)",
                              (a["id"].rsplit("/", 1)[-1], a.get("display_name"),
                               (a.get("summary_stats") or {}).get("h_index") or 0, a.get("cited_by_count") or 0))
            for doi, w in works.items():
                ids = [((a.get("author") or {}).get("id") or "").rsplit("/", 1)[-1] for a in (w.get("authorships") or [])[:20]]
                if any(i and not c.execute("SELECT 1 FROM author_h WHERE id=?", (i,)).fetchone() for i in ids):
                    continue  # an author lookup failed: check this paper again next run, not as "not prominent"
                auth = []
                for a in (w.get("authorships") or [])[:20]:
                    aid = ((a.get("author") or {}).get("id") or "").rsplit("/", 1)[-1]
                    r = c.execute("SELECT name, h FROM author_h WHERE id=?", (aid,)).fetchone()
                    auth.append({"name": (a.get("author") or {}).get("display_name"), "h": r[1] if r else 0})
                top = max(auth, key=lambda x: x["h"], default={"name": None, "h": 0})
                cites = w.get("cited_by_count") or 0
                c.execute("INSERT OR REPLACE INTO prominence VALUES(?,?,?,?,?,?,?)",
                          (doi, now_iso(), cites, json.dumps(auth[:8]), top["name"], top["h"],
                           int(cites >= PAPER_CITES or (top["h"] >= AUTHOR_H and cites >= AUTHOR_MIN_CITES))))
            c.commit()
    log("prominence: " + str(c.execute("SELECT COUNT(*), SUM(prominent) FROM prominence").fetchone()))


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 20)
