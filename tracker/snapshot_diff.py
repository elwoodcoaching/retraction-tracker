"""Compare Crossref's yearly public data files to find past metadata changes.

Crossref publishes a full copy of its metadata every year (2020 onward).
Comparing two years shows every paper whose title, abstract, authors or
reference list changed between them, and whether a correction or retraction
notice explains it. This finds silent changes made long before the daily
tracker started.

This runs on a rented machine, not in GitHub Actions: each yearly file is
about 200 GB compressed. See SNAPSHOTS.md for the steps.

  # 1. Export the list of papers in scope from the tracker database
  python snapshot_diff.py export-scope scope_dois.txt
  # 2. Fingerprint each extracted yearly file (run once per year)
  python snapshot_diff.py fingerprint /data/crossref-2021 fp2021.sqlite --scope scope_dois.txt
  python snapshot_diff.py fingerprint /data/crossref-2026 fp2026.sqlite --scope scope_dois.txt
  # 3. Compare two years, using the tracker's notices to set aside announced changes
  python snapshot_diff.py diff fp2021.sqlite fp2026.sqlite changes_2021_2026.jsonl
  # 4. Load the candidates into the tracker's review queue
  python snapshot_diff.py import changes_2021_2026.jsonl
"""
import glob
import gzip
import json
import multiprocessing as mp
import os
import re
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from metawatch import fingerprint  # same fingerprint as the daily check  # noqa: E402

DOI_RE = re.compile(r'"DOI"\s*:\s*"([^"]+)"')
COLS = ["doi", "deposited", "f_title", "f_abstract", "f_authors", "f_refs", "n_refs", "n_authors", "authors", "updated_by"]
SCOPE = None


def _init(scope_path):
    global SCOPE
    SCOPE = set(l.strip() for l in open(scope_path) if l.strip())


def _records(path):
    """Yield metadata records from one file: JSON-lines, or an {"items": [...]} file (2020-2022)."""
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt", encoding="utf-8", errors="replace") as f:
        head = f.read(2048)
        f.seek(0)
        if head.lstrip().startswith('{"items"') or '"items":' in head[:200]:
            for it in json.load(f).get("items", []):
                yield it
        else:
            for line in f:
                m = DOI_RE.search(line)
                if m and m.group(1).lower() in SCOPE:  # skip parsing records outside scope
                    yield json.loads(line)


def _work(path):
    out = []
    for it in _records(path):
        doi = (it.get("DOI") or "").lower()
        if doi in SCOPE:
            fp = fingerprint(it)
            out.append(tuple(fp[k] for k in COLS))
    return out


def cmd_fingerprint(folder, db_path, scope_path, procs=None):
    files = sorted(glob.glob(os.path.join(folder, "**", "*.json*"), recursive=True))
    print(f"{len(files)} files")
    con = sqlite3.connect(db_path)
    con.execute(f"CREATE TABLE IF NOT EXISTS fp({' ,'.join(c + (' TEXT PRIMARY KEY' if c == 'doi' else '') for c in COLS)}) WITHOUT ROWID")
    with mp.Pool(procs or os.cpu_count(), initializer=_init, initargs=(scope_path,)) as pool:
        for i, rows in enumerate(pool.imap_unordered(_work, files, chunksize=4)):
            con.executemany(f"INSERT OR REPLACE INTO fp VALUES({','.join('?' * len(COLS))})", rows)
            if i % 200 == 0:
                con.commit()
                print(f"{i}/{len(files)} files, {con.execute('SELECT COUNT(*) FROM fp').fetchone()[0]} papers")
    con.commit()


def cmd_diff(old_db, new_db, out_path):
    con = sqlite3.connect(new_db)
    con.execute(f"ATTACH DATABASE ? AS o", (old_db,))
    # Notices from the tracker, to set aside changes a correction or retraction explains.
    sys.path.insert(0, HERE)
    import common
    tc = common.db()
    noticed = {r[0]: r[1] for r in tc.execute(
        "SELECT target_doi, MAX(date) FROM (SELECT target_doi, date FROM notices UNION ALL SELECT target_doi, date FROM rw) GROUP BY target_doi")}
    n = kept = 0
    with open(out_path, "w") as out:
        for row in con.execute(f"""SELECT {','.join('n.' + c for c in COLS)}, {','.join('o.' + c for c in COLS)}
                                   FROM fp n JOIN o.fp o ON o.doi = n.doi WHERE n.deposited != o.deposited"""):
            new, old = dict(zip(COLS, row[:len(COLS)])), dict(zip(COLS, row[len(COLS):]))
            n += 1
            changed, sev, detail = [], 0, {}
            if new["f_authors"] != old["f_authors"]:
                a_old, a_new = json.loads(old["authors"] or "[]"), json.loads(new["authors"] or "[]")
                added, removed = [a for a in a_new if a not in a_old], [a for a in a_old if a not in a_new]
                if added or removed:
                    changed.append("authors"); sev = 3
                    detail.update(authors_added=added, authors_removed=removed)
                elif a_old != a_new:
                    changed.append("author order"); sev = max(sev, 2)
            if new["f_title"] != old["f_title"]:
                changed.append("title"); sev = 3
            if old["f_abstract"] and new["f_abstract"] and new["f_abstract"] != old["f_abstract"]:
                changed.append("abstract"); sev = max(sev, 2)
            if old["f_refs"] and new["f_refs"] and new["f_refs"] != old["f_refs"]:
                changed.append("references"); sev = max(sev, 2)
                detail.update(references_before=old["n_refs"], references_after=new["n_refs"])
            if not changed:
                continue
            note = noticed.get(new["doi"])
            announced = bool(set(json.loads(new["updated_by"] or "[]")) - set(json.loads(old["updated_by"] or "[]"))) \
                or bool(note and note >= (old["deposited"] or "")[:10])
            detail["deposited_before"], detail["deposited_after"] = old["deposited"], new["deposited"]
            out.write(json.dumps({"doi": new["doi"], "severity": 0 if announced else sev,
                                  "status": "announced" if announced else "new",
                                  "summary": f"{', '.join(changed).capitalize()} changed between Crossref's yearly copies",
                                  "detail": detail}) + "\n")
            kept += 1
    print(f"{n} papers re-filed between the two copies; {kept} with a change that matters")


def cmd_import(path):
    sys.path.insert(0, HERE)
    import common
    c = common.db()
    n = 0
    for line in open(path):
        r = json.loads(line)
        if c.execute("SELECT 1 FROM changes WHERE doi=? AND kind='snapshot' AND summary=?", (r["doi"], r["summary"])).fetchone():
            continue
        c.execute("""INSERT INTO changes(doi,kind,detected,severity,summary,detail,evidence,status)
                     VALUES(?,?,?,?,?,?,?,?)""",
                  (r["doi"], "snapshot", common.now_iso(), r["severity"], r["summary"], json.dumps(r["detail"]),
                   json.dumps({"crossref": f"https://api.crossref.org/works/{r['doi']}"}), r["status"]))
        n += 1
    c.commit()
    print(f"imported {n} candidates")


def cmd_export_scope(path):
    sys.path.insert(0, HERE)
    import common
    c = common.db()
    with open(path, "w") as f:
        for (doi,) in c.execute("SELECT doi FROM scope"):
            f.write(doi + "\n")


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        print(__doc__)
    elif a[0] == "export-scope":
        cmd_export_scope(a[1])
    elif a[0] == "fingerprint":
        cmd_fingerprint(a[1], a[2], a[a.index("--scope") + 1])
    elif a[0] == "diff":
        cmd_diff(a[1], a[2], a[3])
    elif a[0] == "import":
        cmd_import(a[1])
