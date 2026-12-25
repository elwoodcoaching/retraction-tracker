"""Watch the full text of widely cited open-access papers.

For each paper with an open-access PDF and 50+ citations (about 355,000),
download the PDF, extract its text and keep a compact fingerprint:
  * every number in the paper (statistics, sample sizes, p-values),
  * a MinHash signature of the wording, so small edits can be told apart
    from a different file at the same address.
Papers are revisited in rotation. When a later copy differs, the change is
logged as a candidate, with Wayback Machine copies as evidence.

The first time a paper is fingerprinted, the job also asks the Wayback
Machine to archive it (a few hundred a day), so an independent copy of the
version we saw exists.
"""
import concurrent.futures as cf
import json
import re
import struct
import subprocess
import sys
import tempfile

import numpy as np

from common import (Budget, db, get, h64, log, notice_since, now_iso)

NPERM = 64
MASK = (1 << 61) - 1
_A = [(6364136223846793005 * (i + 1) + 1442695040888963407) & MASK for i in range(NPERM)]
_B = [(1442695040888963407 * (i + 7) + 6364136223846793005) & MASK for i in range(NPERM)]

STAMP = re.compile(r"(downloaded (from|by)|this content downloaded|terms (and conditions|of use)|"
                   r"all use subject to|for personal use only|copyright clearance|"
                   r"https?://\S+|www\.\S+|\b\d{1,2} (jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]* \d{4}\b|"
                   r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}:\d{2}(:\d{2})?\b)", re.I)
NUM = re.compile(r"(?<![\w.,])-?(?:\d+(?:[.,]\d+)*|\.\d+)%?")


def pdf_text(data):
    with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
        f.write(data)
        f.flush()
        try:
            out = subprocess.run(["pdftotext", "-q", "-enc", "UTF-8", f.name, "-"],
                                 capture_output=True, timeout=120).stdout
        except Exception:
            return None, 0
    txt = out.decode("utf-8", "replace")
    return txt, txt.count("\f") + 1


def normalize(txt):
    lines = []
    for ln in txt.splitlines():
        ln = ln.strip()
        if not ln or len(ln) < 3 or ln.isdigit():
            continue  # blank lines and bare page numbers
        if STAMP.search(ln) and len(ln) < 200:
            continue  # download stamps, dates, URLs, licence boilerplate
        lines.append(ln)
    t = " ".join(lines).lower().replace("−", "-")
    t = re.sub(r"-\s+(?=[a-z])", "", t)  # re-join hyphenated line breaks
    return re.sub(r"\s+", " ", t)


def numbers(t):
    return NUM.findall(t)


def minhash(t):
    words = t.split()
    sh = np.fromiter((h64(" ".join(words[i:i + 8])) & MASK for i in range(0, max(1, len(words) - 7))),
                     dtype=np.uint64)
    if sh.size == 0:
        return b"\x00" * (8 * NPERM)
    a = np.array(_A, dtype=np.uint64)[:, None]
    b = np.array(_B, dtype=np.uint64)[:, None]
    sig = ((a * sh[None, :] + b) & np.uint64(MASK)).min(axis=1)  # uint64 arithmetic wraps by design
    return sig.astype("<u8").tobytes()


def similarity(m1, m2):
    a, b = struct.unpack(f"<{NPERM}Q", m1), struct.unpack(f"<{NPERM}Q", m2)
    return sum(x == y for x, y in zip(a, b)) / NPERM


def fingerprint_bytes(data):
    if not data or not data[:5].startswith(b"%PDF"):
        return None
    txt, pages = pdf_text(data)
    if not txt or len(txt) < 2000:
        return None  # scanned or empty PDF: nothing reliable to compare
    t = normalize(txt)
    nums = numbers(t)
    return {"n_chars": len(t), "n_pages": pages, "f_numbers": h64("|".join(sorted(nums))),
            "n_numbers": len(nums), "minhash": minhash(t), "_nums": nums}


def fetch(url):
    return get(url, timeout=60, tries=2, raw=True,
               headers={"Accept": "application/pdf,*/*;q=0.8"})


def wayback_save(url):
    """Ask the Wayback Machine to archive a URL; returns the archive URL or None."""
    r = get("https://web.archive.org/save/" + url, timeout=180, tries=1, raw=True)
    return f"https://web.archive.org/web/{now_iso()[:10].replace('-', '')}/{url}" if r else None


def wayback_closest(url, before=None):
    p = {"url": url, "output": "json", "fl": "timestamp,original,statuscode,mimetype",
         "filter": "statuscode:200", "limit": "-1" if before else "1"}
    if before:
        p["to"] = before.replace("-", "")[:8]
    d = get("https://web.archive.org/cdx/search/cdx", p, timeout=90, tries=3)
    if not d or len(d) < 2:
        return None
    ts, orig = d[-1][0], d[-1][1]
    return {"ts": ts, "view": f"https://web.archive.org/web/{ts}/{orig}",
            "raw": f"https://web.archive.org/web/{ts}id_/{orig}"}


def number_diff(old_nums, new_nums, k=12):
    from collections import Counter
    a, b = Counter(old_nums), Counter(new_nums)
    gone = list((a - b).elements())[:k]
    added = list((b - a).elements())[:k]
    return gone, added


def check(row, saves_left):
    doi, url, prev = row
    data = fetch(url)
    fp = fingerprint_bytes(data)
    out = {"doi": doi, "url": url, "fp": fp, "change": None, "archived": None}
    if fp is None:
        return out
    if prev is None:
        if saves_left > 0:
            out["archived"] = wayback_save(url)
        return out
    sim = similarity(prev["minhash"], fp["minhash"])
    if prev["f_numbers"] == fp["f_numbers"] and sim >= 0.97:
        return out
    replaced = sim < 0.35  # a very different file now sits at this address: logged, never skipped
    detail = {"wording_similarity": round(sim, 3), "numbers_before": prev["n_numbers"],
              "numbers_after": fp["n_numbers"], "pages_before": prev["n_pages"], "pages_after": fp["n_pages"]}
    old = wayback_closest(url, prev["checked"])
    if old:
        od = get(old["raw"], timeout=120, tries=2, raw=True)
        ofp = fingerprint_bytes(od)
        if ofp:
            gone, added = number_diff(ofp["_nums"], fp["_nums"])
            detail["numbers_removed"], detail["numbers_added"] = gone, added
    nums_changed = prev["f_numbers"] != fp["f_numbers"]
    sev = 3 if nums_changed and sim >= 0.8 else 2 if nums_changed or sim < 0.9 else 1
    what = "Numbers and wording" if nums_changed and sim < 0.97 else "Numbers" if nums_changed else "Wording"
    summary = (f"{what} changed in the open-access full text" if not replaced
               else "The open-access file was replaced by a substantially different file")
    if replaced:
        sev = 2
    out["change"] = {"severity": sev, "summary": summary,
                     "detail": detail,
                     "evidence": {"current": url, "earlier_archive": old["view"] if old else None,
                                  "first_fingerprinted": prev["checked"]}}
    out["archived"] = wayback_save(url) if saves_left > 0 else None
    return out


def run(minutes, per_run=12000, workers=8, saves=250):
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS main.priority(doi TEXT PRIMARY KEY, score REAL, why TEXT) WITHOUT ROWID")
    b = Budget(minutes)
    # A quiet edit shows only when a paper is read twice, so rereads get two turns for every new paper. Before
    # 2026-12-24 new papers always came first, which meant nothing would have been reread until all had been read once.
    base = """SELECT s.doi, s.oa_pdf, t.checked, t.n_pages, t.f_numbers, t.n_numbers, t.minhash
              FROM scope s LEFT JOIN text_fp t ON t.doi = s.doi LEFT JOIN prominence p ON p.doi = s.doi
              LEFT JOIN priority q ON q.doi = s.doi WHERE s.oa_pdf IS NOT NULL AND COALESCE(t.fails, 0) < 3 AND """
    again = c.execute(base + """t.checked < date('now', '-7 days')
        ORDER BY (s.cites >= 500 OR COALESCE(p.prominent, 0) = 1 OR q.doi IS NOT NULL) DESC, t.checked LIMIT ?""", (per_run,)).fetchall()
    first = c.execute(base + "t.checked IS NULL ORDER BY COALESCE(q.score, 0) DESC, s.cites DESC LIMIT ?", (per_run,)).fetchall()
    rows, a, f = [], iter(again), iter(first)
    while len(rows) < per_run:
        turn = [x for x in (next(a, None), next(a, None), next(f, None)) if x is not None]
        if not turn:
            break
        rows += turn
    log(f"textwatch: {len(again)} papers due to be reread, {len(first)} not read yet")
    log(f"textwatch: {len(rows)} papers queued")
    done = changes = 0
    with cf.ThreadPoolExecutor(workers) as ex:
        futs = {}
        it = iter(rows)
        def submit():
            nonlocal saves
            r = next(it, None)
            if r is None or not b.left():
                return
            prev = None if r[2] is None else {"checked": r[2], "n_pages": r[3], "f_numbers": r[4],
                                                "n_numbers": r[5], "minhash": r[6]}
            futs[ex.submit(check, (r[0], r[1], prev), saves)] = r
            if prev is None:
                saves -= 1
        for _ in range(workers * 2):
            submit()
        while futs:
            for f in cf.as_completed(list(futs)):
                futs.pop(f)
                try:
                    res = f.result()
                except Exception:
                    res = None
                if res:
                    fp = res["fp"]
                    if fp is None:
                        c.execute("""INSERT INTO text_fp(doi,url,checked,fails) VALUES(?,?,?,1)
                                     ON CONFLICT(doi) DO UPDATE SET fails=COALESCE(fails,0)+1, checked=excluded.checked""",
                                  (res["doi"], res["url"], now_iso()))
                        row = c.execute("SELECT fails, minhash FROM text_fp WHERE doi=?", (res["doi"],)).fetchone()
                        if row and row[0] == 3 and row[1] is not None:
                            # It was readable before and now isn't, three times running: log it, low severity.
                            c.execute("""INSERT INTO changes(doi,kind,detected,severity,summary,detail,evidence,status)
                                         VALUES(?,?,?,1,?,?,?,'new')""",
                                      (res["doi"], "fulltext", now_iso(), "Open-access copy no longer available",
                                       json.dumps({}), json.dumps({"current": res["url"]})))
                    else:
                        c.execute("""INSERT INTO text_fp(doi,url,checked,n_chars,n_pages,f_numbers,n_numbers,minhash,fails,archived)
                                     VALUES(?,?,?,?,?,?,?,?,0,?) ON CONFLICT(doi) DO UPDATE SET
                                     url=excluded.url, checked=excluded.checked, n_chars=excluded.n_chars,
                                     n_pages=excluded.n_pages, f_numbers=excluded.f_numbers,
                                     n_numbers=excluded.n_numbers, minhash=excluded.minhash, fails=0,
                                     archived=COALESCE(excluded.archived, text_fp.archived)""",
                                  (res["doi"], res["url"], now_iso(), fp["n_chars"], fp["n_pages"],
                                   fp["f_numbers"], fp["n_numbers"], fp["minhash"], res["archived"]))
                    if res["change"]:
                        ch = res["change"]
                        ann = notice_since(c, res["doi"], ch["evidence"]["first_fingerprinted"])
                        c.execute("""INSERT INTO changes(doi,kind,detected,severity,summary,detail,evidence,status)
                                     VALUES(?,?,?,?,?,?,?,?)""",
                                  (res["doi"], "fulltext", now_iso(), 0 if ann else ch["severity"], ch["summary"],
                                   json.dumps(ch["detail"]), json.dumps(ch["evidence"]),
                                   "announced" if ann else "new"))
                        changes += 1
                done += 1
                if done % 500 == 0:
                    c.commit()
                    log(f"textwatch: {done} checked, {changes} candidates")
                submit()
                break
    c.commit()
    log(f"textwatch: {done} checked, {changes} candidates")


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 120)
