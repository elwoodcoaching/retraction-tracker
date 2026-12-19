"""Build and refresh the list of papers in scope from OpenAlex.

Walks every social-science and psychology journal article with a DOI,
published 2005-2025 (about 10.8 million), 200 at a time. The walk is
resumable: each daily run continues where the last one stopped, and a
complete pass is redone every 60 days to pick up citation counts and
new open-access copies.
"""
import sys
import time

from common import (SCOPE_FILTER, TEXT_TIER_MIN_CITES, Budget, db, kv_get, kv_set,
                    log, norm_doi, openalex, src_id, today)

SELECT = "doi,publication_year,cited_by_count,primary_topic,primary_location,best_oa_location"


def run(minutes):
    c = db()
    b = Budget(minutes)
    st = kv_get(c, "scope_walk", {"cursor": "*", "started": today(), "done": None})
    if st.get("done"):
        last = time.mktime(time.strptime(st["done"], "%Y-%m-%d"))
        if time.time() - last < 60 * 86400:
            log("scope: complete pass is recent, skipping")
            return
        st = {"cursor": "*", "started": today(), "done": None}
    n = 0
    while b.left() and st["cursor"]:
        d = openalex("works", filter=SCOPE_FILTER, select=SELECT,
                     **{"per-page": "200", "cursor": st["cursor"]})
        if not d:
            log("scope: OpenAlex request failed, will resume next run")
            break
        rows = []
        for w in d.get("results", []):
            doi = norm_doi(w.get("doi"))
            if not doi:
                continue
            pt = w.get("primary_topic") or {}
            field = int(str((pt.get("field") or {}).get("id", "0")).rsplit("/", 1)[-1] or 0)
            cites = w.get("cited_by_count") or 0
            sid = src_id(c, (w.get("primary_location") or {}).get("source"))
            pdf = (w.get("best_oa_location") or {}).get("pdf_url") if cites >= TEXT_TIER_MIN_CITES else None
            rows.append((doi, field, w.get("publication_year"), cites, sid, pdf))
        c.executemany("""INSERT INTO scope(doi,field,year,cites,src,oa_pdf) VALUES(?,?,?,?,?,?)
            ON CONFLICT(doi) DO UPDATE SET field=excluded.field, year=excluded.year,
            cites=excluded.cites, src=excluded.src, oa_pdf=COALESCE(excluded.oa_pdf, scope.oa_pdf)""", rows)
        n += len(rows)
        st["cursor"] = (d.get("meta") or {}).get("next_cursor")
        if not st["cursor"]:
            st["done"] = today()
        kv_set(c, "scope_walk", st)
        if n % 20000 < 200:
            log(f"scope: +{n} this run")
    total = c.execute("SELECT COUNT(*) FROM scope").fetchone()[0]
    log(f"scope: added/updated {n}; {total} papers in scope; pass done={st.get('done')}")


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 60)
