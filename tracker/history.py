"""Find changes that were made before the tracker started watching.

Two passes, most-cited papers first:

1. Screen. Ask the Wayback Machine's index (CDX) for every archived copy of
   each open-access PDF in the text tier. The index lists a content
   fingerprint (digest) for every capture, so one cheap request shows how many
   distinct versions of the file have existed and when, without downloading
   anything.
2. Compare. For papers with more than one distinct version, download the
   versions from the archive itself and compare them in order: wording,
   every number, page count. This works even if the publisher's own site now
   blocks downloads.

Nothing is dismissed for looking "cosmetic". A file swapped for a very
different one is logged as a replacement, never skipped, because a
wholesale swap is the easiest way to hide an edit. Re-typeset files with the
same wording and numbers drop out on their own, because the comparison runs
on normalized text, not on file bytes.
"""
import json
import sys

from common import Budget, db, get, log, notice_since, now_iso
from textwatch import fingerprint_bytes, number_diff, similarity

CDX = "https://web.archive.org/cdx/search/cdx"
MAX_VERSIONS = 5  # downloads per paper: the first, the last and up to 3 between


def screen(c, b, per_run):
    c.execute("CREATE TABLE IF NOT EXISTS main.priority(doi TEXT PRIMARY KEY, score REAL, why TEXT) WITHOUT ROWID")
    # Prominent papers and the other work of repeat-retraction authors first, then by citations.
    rows = c.execute("""SELECT s.doi, s.oa_pdf FROM scope s
        LEFT JOIN prominence p ON p.doi=s.doi LEFT JOIN priority q ON q.doi=s.doi
        WHERE s.oa_pdf IS NOT NULL AND s.doi NOT IN (SELECT doi FROM cdx)
        ORDER BY COALESCE(p.prominent,0) DESC, COALESCE(q.score,0) DESC, s.cites DESC LIMIT ?""", (per_run,)).fetchall()
    n = multi = misses = 0
    for doi, url in rows:
        if not b.left():
            break
        d = get(CDX, {"url": url, "output": "json", "fl": "timestamp,digest,length",
                      "filter": "statuscode:200", "collapse": "digest", "limit": "200"}, timeout=45, tries=1)
        if d is None:
            misses += 1
            if misses >= 8 and not n:
                log("history: the archive's index is not answering from here today; stopping early")
                break
            continue  # unreachable today: try again tomorrow
        caps = d[1:] if d else []
        c.execute("INSERT OR REPLACE INTO cdx(doi,url,checked,n_digests,first_ts,last_ts,versions) VALUES(?,?,?,?,?,?,?)",
                  (doi, url, now_iso(), len(caps), caps[0][0] if caps else None, caps[-1][0] if caps else None,
                   json.dumps(caps[:200])))
        n += 1
        multi += len(caps) > 1
        if n % 200 == 0:
            c.commit()
    c.commit()
    log(f"history: screened {n} papers in the archive index; {multi} have more than one archived version")


def pick(versions):
    """The first and last distinct versions, plus up to three evenly spaced between."""
    if len(versions) <= MAX_VERSIONS:
        return versions
    step = (len(versions) - 1) / (MAX_VERSIONS - 1)
    return [versions[round(i * step)] for i in range(MAX_VERSIONS)]


def compare(c, b, per_run):
    rows = c.execute("""SELECT x.doi, x.url, x.versions FROM cdx x JOIN scope s ON s.doi=x.doi
        LEFT JOIN priority q ON q.doi=x.doi
        WHERE x.n_digests > 1 AND x.compared IS NULL AND COALESCE(x.fails,0) < 3 ORDER BY COALESCE(q.score,0) DESC, s.cites DESC LIMIT ?""", (per_run,)).fetchall()
    n = found = done = 0
    for doi, url, versions in rows:
        if not b.left(90):  # a paper cut off halfway would be marked as compared
            break
        n += 1
        vs = pick(json.loads(versions))
        fps = []
        for ts, digest, length in vs:
            raw = get(f"https://web.archive.org/web/{ts}id_/{url}", timeout=120, tries=2, raw=True)
            fp = fingerprint_bytes(raw)
            if fp:
                fps.append((ts, fp))
        if len(fps) < 2:
            c.execute("UPDATE cdx SET fails=COALESCE(fails,0)+1 WHERE doi=?", (doi,))
            continue  # fewer than two copies could be read, so nothing was compared
        c.execute("UPDATE cdx SET compared=? WHERE doi=?", (now_iso(), doi))
        done += 1
        for (t0, a), (t1, z) in zip(fps, fps[1:]):
            sim = similarity(a["minhash"], z["minhash"])
            nums = a["f_numbers"] != z["f_numbers"]
            if not nums and sim >= 0.97:
                continue  # same wording and numbers: re-typeset or re-stamped only
            d0, d1 = f"{t0[:4]}-{t0[4:6]}-{t0[6:8]}", f"{t1[:4]}-{t1[4:6]}-{t1[6:8]}"
            gone, added = number_diff(a["_nums"], z["_nums"])
            if sim < 0.35:
                summary, sev = "The archived file was replaced by a substantially different file", 2
            elif nums:
                summary, sev = "Numbers changed between archived versions", 3 if sim >= 0.8 else 2
            else:
                summary, sev = "Wording changed between archived versions", 2 if sim < 0.9 else 1
            ann = notice_since(c, doi, d0, slack_days=0)
            c.execute("""INSERT INTO changes(doi,kind,detected,severity,summary,detail,evidence,status)
                         VALUES(?,?,?,?,?,?,?,?)""",
                      (doi, "history", now_iso(), 0 if ann else sev, summary,
                       json.dumps({"wording_similarity": round(sim, 3), "numbers_removed": gone, "numbers_added": added,
                                   "pages_before": a["n_pages"], "pages_after": z["n_pages"],
                                   "version_dates": [d0, d1]}),
                       json.dumps({"earlier_archive": f"https://web.archive.org/web/{t0}/{url}",
                                   "later_archive": f"https://web.archive.org/web/{t1}/{url}", "current": url}),
                       "announced" if ann else "new"))
            found += 1
        if n % 50 == 0:
            c.commit()
    c.commit()
    log(f"history: compared {done} of {n} papers with several archived versions; {found} changes logged")


def run(minutes, per_run=15000):
    c = db()
    c.execute("""CREATE TABLE IF NOT EXISTS tx.cdx(doi TEXT PRIMARY KEY, url TEXT, checked TEXT, n_digests INTEGER,
                 first_ts TEXT, last_ts TEXT, versions TEXT, compared TEXT) WITHOUT ROWID""")
    try:
        c.execute("ALTER TABLE tx.cdx ADD COLUMN fails INTEGER")
    except Exception:
        pass  # already there
    screen(c, Budget(minutes * 0.4), per_run)
    compare(c, Budget(minutes * 0.6), per_run)


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 60)
