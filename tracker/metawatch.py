"""Watch publisher metadata for unannounced changes.

Every day, publishers re-file metadata for tens of thousands of papers
with Crossref. For each re-filed paper in scope, compare the new record
with the last one we saw: title, abstract, author list and reference
list. A change counts as a candidate when no correction, erratum or
retraction notice for that paper has appeared.

A second, slower pass fingerprints papers we haven't seen yet, 100 at a
time, so every paper in scope gets a baseline.
"""
import datetime
import html
import json
import re
import sys

from common import (Budget, crossref, db, h64, kv_get, kv_set, log, norm_doi,
                    notice_since, now_iso)

SELECT = "DOI,title,abstract,author,reference,references-count,updated-by,deposited"


def clean(s):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    return re.sub(r"\s+", " ", s).strip()


def loose(s):
    return re.sub(r"[^a-z0-9]+", "", clean(s).lower())


def fingerprint(it):
    title = clean(" ".join(it.get("title") or []))
    abstract = clean(it.get("abstract"))
    authors = [f"{clean(a.get('family') or a.get('name') or '')}, {clean(a.get('given') or '')[:1]}"
               for a in it.get("author") or []]
    refs = []
    for r in it.get("reference") or []:
        refs.append(norm_doi(r.get("DOI")) or loose(r.get("unstructured") or r.get("article-title") or r.get("key") or "")[:80])
    upd = sorted(norm_doi(u.get("DOI")) or "" for u in it.get("updated-by") or [])
    dep = (it.get("deposited") or {}).get("date-time")
    return {
        "doi": norm_doi(it["DOI"]), "deposited": dep,
        "f_title": h64(loose(title)), "f_abstract": h64(loose(abstract)) if abstract else 0,
        "f_authors": h64("|".join(loose(a) for a in authors)), "f_refs": h64("|".join(sorted(refs))) if refs else 0,
        "n_refs": len(refs) if refs else (it.get("references-count") or 0), "n_authors": len(authors),
        "authors": json.dumps(authors[:40]), "updated_by": json.dumps(upd),
        "_title": title, "_abstract": abstract,
    }


COLS = ["doi", "deposited", "f_title", "f_abstract", "f_authors", "f_refs", "n_refs",
        "n_authors", "authors", "updated_by"]


def save(c, fp):
    c.execute(f"INSERT OR REPLACE INTO meta_fp({','.join(COLS)},seen) VALUES({','.join('?' * len(COLS))},?)",
              [fp[k] for k in COLS] + [now_iso()])


def announced_since(c, doi, since_iso, fp_new, old_updated_by):
    """True if a notice for this paper appeared after we last saw it."""
    new = set(json.loads(fp_new["updated_by"])) - set(json.loads(old_updated_by or "[]"))
    return bool(new) or notice_since(c, doi, since_iso)


def compare(c, old, fp):
    """Record a candidate if something that matters changed without a notice."""
    (doi, dep, seen, f_title, f_abstract, f_authors, f_refs, n_refs, n_authors,
     authors_old, upd_old) = old
    if dep == fp["deposited"] or dep == "none" or f_title is None:
        return
    changed, sev, detail = [], 0, {}
    if f_authors != fp["f_authors"]:
        a_old, a_new = json.loads(authors_old or "[]"), json.loads(fp["authors"])
        added = [a for a in a_new if a not in a_old]
        removed = [a for a in a_old if a not in a_new]
        if added or removed:
            changed.append("authors"); sev = max(sev, 3)
            detail["authors_added"], detail["authors_removed"] = added, removed
        elif a_old != a_new:
            changed.append("author order"); sev = max(sev, 2)
            detail["authors_before"], detail["authors_after"] = a_old, a_new
    if f_title != fp["f_title"]:
        changed.append("title"); sev = max(sev, 3)
        detail["title_after"] = fp["_title"]
    if f_abstract and fp["f_abstract"] and f_abstract != fp["f_abstract"]:
        changed.append("abstract"); sev = max(sev, 2)
        detail["abstract_after"] = fp["_abstract"][:2000]
    if f_refs and fp["f_refs"] and f_refs != fp["f_refs"]:
        d = (fp["n_refs"] or 0) - (n_refs or 0)
        changed.append("references"); sev = max(sev, 2 if abs(d) >= 1 else 1)
        detail["references_before"], detail["references_after"] = n_refs, fp["n_refs"]
    if not changed:
        return
    if announced_since(c, doi, seen, fp, upd_old):
        sev, status = 0, "announced"
    else:
        status = "new"
    summary = f"{', '.join(changed).capitalize()} changed in publisher metadata"
    c.execute("""INSERT INTO changes(doi,kind,detected,severity,summary,detail,evidence,status)
                 VALUES(?,?,?,?,?,?,?,?)""",
              (doi, "metadata", now_iso(), sev, summary, json.dumps(detail),
               json.dumps({"crossref": f"https://api.crossref.org/works/{doi}",
                           "deposited_before": dep, "deposited_after": fp["deposited"]}), status))


def process(c, items):
    dois = [norm_doi(it["DOI"]) for it in items]
    inscope = {r[0] for r in c.execute(
        f"SELECT doi FROM scope WHERE doi IN ({','.join('?' * len(dois))})", dois)}
    n = 0
    for it in items:
        doi = norm_doi(it["DOI"])
        if doi not in inscope:
            continue
        fp = fingerprint(it)
        old = c.execute(f"SELECT {','.join(['doi','deposited','seen'] + COLS[2:])} FROM meta_fp WHERE doi=?", (doi,)).fetchone()
        if old:
            compare(c, old, fp)
        save(c, fp)
        n += 1
    c.commit()
    return n


def daily(c, b):
    """Walk Crossref re-deposits day by day, up to yesterday."""
    yday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    day = kv_get(c, "redeposit_day", yday)
    cur = kv_get(c, "redeposit_cursor", "*")
    while b.left() and day <= yday:
        d = crossref("works", filter=f"from-deposit-date:{day},until-deposit-date:{day},type:journal-article",
                     rows="1000", cursor=cur, select=SELECT)
        if not d:
            log(f"metawatch: request failed on {day}; resuming next run")
            break
        items = d["message"].get("items", [])
        n = process(c, items)
        cur = d["message"].get("next-cursor") if items else None
        if not cur:
            log(f"metawatch: finished re-deposits for {day}")
            day = (datetime.date.fromisoformat(day) + datetime.timedelta(days=1)).isoformat()
            cur = "*"
        kv_set(c, "redeposit_day", day)
        kv_set(c, "redeposit_cursor", cur)


def baseline(c, b):
    """Fingerprint papers in scope that we have no record of yet."""
    total = 0
    while b.left():
        todo = [r[0] for r in c.execute(
            "SELECT doi FROM scope WHERE doi NOT IN (SELECT doi FROM meta_fp) LIMIT 100")]
        if not todo:
            break
        d = crossref("works", filter=",".join("doi:" + x for x in todo), rows="100", select=SELECT)
        if not d:
            log("metawatch: baseline request failed; resuming next run")
            break
        items = d["message"].get("items", [])
        for it in items:
            save(c, fingerprint(it))
        got = {norm_doi(it["DOI"]) for it in items}
        for doi in set(todo) - got:  # not registered with Crossref: mark so we don't retry daily
            c.execute("INSERT OR IGNORE INTO meta_fp(doi,deposited,seen) VALUES(?,?,?)", (doi, "none", now_iso()))
        c.commit()
        total += len(todo)
    left = c.execute("SELECT COUNT(*) FROM scope WHERE doi NOT IN (SELECT doi FROM meta_fp)").fetchone()[0]
    log(f"metawatch: baseline +{total}, {left} papers still without a baseline")


def run(daily_minutes, baseline_minutes):
    c = db()
    daily(c, Budget(daily_minutes))
    baseline(c, Budget(baseline_minutes))


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 60, float(sys.argv[2]) if len(sys.argv) > 2 else 60)
