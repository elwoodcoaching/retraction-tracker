"""Find quiet edits in the text of papers, down to a single number.

Rereading everything is impossible, so each layer decides what the next one reads:
  1. Archive list  PubMed Central publishes a daily list of every paper it holds free of reuse limits (about 9 million),
                   with a checksum for each. One download shows which papers changed or were removed since yesterday.
                   Lists are kept 30 days, so the first run also looks a month back.
  2. Fingerprints  The most-cited papers in every field, and 2,000 papers a day newly added to the archive (followed for
                   90 days), are read once and stored as one short hash per sentence, plus every
                   number in order. When a paper changes, we know which sentences changed and what the numbers were.
  3. Web PDFs      Top-cited papers that aren't in the archive are read from the web and reread about every two weeks.
                   A change must look the same on two visits, because PDF text can come out differently.

Changes are then sorted: results, conclusions, disclosures and authorship go to review; layout and typos are only counted.
Runs beside the wide watch and writes only to text.sqlite, so the two never compete for the same file.

Usage: python deepread.py MINUTES
"""
import concurrent.futures as cf
import csv
import datetime
import difflib
import gzip
import hashlib
import io
import json
import multiprocessing as mp
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib

import numpy as np

import common
from common import STATE_DIR, UA, crossref, log, norm_doi, now_iso, openalex, today

S3 = os.environ.get("PMC_BUCKET", "https://pmc-oa-opendata.s3.amazonaws.com")
INV = "inventory-reports/pmc-oa-opendata/metadata/"
TOP = "citation_normalized_percentile.is_in_top_1_percent:true,publication_year:2005-" + today()[:4]
KINDS = "type:article|review,has_doi:true"
ARCHIVE_MAX = 200000    # the caps keep the saved file under GitHub's 2 GB limit
WEB_MAX = 100000        # rereading this many every two weeks is well within one daily run
KEEP_WORDS = 100000     # papers whose key sentences are kept, so a review can show the old wording
FRESH_DAYS = 90
FRESH_PER_DAY = 2000
WEB_GAP = 13            # days between visits to a web PDF
MAX_BYTES = 1_600_000_000   # GitHub refuses a saved file over 2 GB
BULK = 40               # this many removals from one journal at once is housekeeping

SCHEMA = """
CREATE TABLE IF NOT EXISTS dr_kv(k TEXT PRIMARY KEY, v BLOB) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS dr_doc(k TEXT PRIMARY KEY, lane TEXT, doi TEXT, cites INTEGER, url TEXT, journal TEXT, state TEXT,
  added TEXT, checked TEXT, sha TEXT, etag TEXT, h BLOB, s BLOB, n BLOB, words BLOB, pend TEXT, fails INTEGER DEFAULT 0) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS dr_due ON dr_doc(lane, state, checked);
CREATE TABLE IF NOT EXISTS dr_gone(k TEXT PRIMARY KEY, first TEXT, looked TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS dr_found(id INTEGER PRIMARY KEY, doi TEXT, day TEXT, severity INTEGER, summary TEXT, detail TEXT, evidence TEXT, key TEXT, sent INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS dr_day(day TEXT, what TEXT, n INTEGER, PRIMARY KEY(day, what)) WITHOUT ROWID;
"""


# ---------------------------------------------------------------- text to sentences

DASH = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2212"), "-")
NUM = re.compile(r"\d+(?:[.,]\d+)*")
SPLIT = re.compile(r"(?<=[.!?])[\])\"\u201d]?\s+(?=[\[(\"\u201c]?[A-Z0-9])")
SKIP = {"ref-list", "ref", "xref", "graphic", "media", "supplementary-material", "journal-meta", "permissions", "self-uri",
        "related-article", "pub-date", "history", "counts", "custom-meta-group", "tex-math", "processing-meta", "fn-group-skip"}
DISCLOSE = re.compile(r"conflict|competing|\bcoi\b|disclos|funding|financial|ethic|data availab|consent|acknowledg", re.I)
STAT = re.compile(r"\bp\s*[<>=]|\bci\b|confidence interval|\bn\s*=|odds ratio|hazard|\bor\s*[=:]|\bmean|\bsd\b|\d\s*%|significan|\bbeta\b|correlat", re.I)
CONCL = re.compile(r"^(conclu|discussion|interpretation|implication)", re.I)
NEG = re.compile(r"\b(not|no|never|without|neither|nor|fail\w*|lack\w*|cannot|non)\b", re.I)
NOISE = re.compile(r"(downloaded (from|by)|all rights reserved|copyright|creative commons|https?://|www\.|\bdoi\b|^page \d+|for personal use|"
                   r"author manuscript|available in pmc|received:?\s|accepted:?\s|published online|correspondence|citation:)", re.I)


def norm(t):
    """Keep only letters, digits and the signs that carry meaning, so spacing, ligatures and dash styles never count as edits."""
    t = unicodedata.normalize("NFKC", t).translate(DASH).lower()
    t = re.sub(r"(?<=\d),(?=\d{3}\b)", "", t)
    t = re.sub(r"(?<!\w)-(?=[.\d])", "\u00ac", t)                 # a minus sign, not a hyphen
    t = re.sub(r"(?<![\d.])\.(?=\d)", "0.", t)                    # .05 and 0.05 are the same number
    t = re.sub(r"(?<=\d)\.(?=\d)", "\u00b7", t)                 # a decimal point, not a full stop
    return re.sub(r"[^0-9a-z<>=%\u00b1\u00ac\u00b7\u0370-\u03ff\u00e0-\u024f\u0400-\u9fff]+", "", t)


def sentences(text, part):
    return [(part, s.strip()) for s in SPLIT.split(re.sub(r"\s+", " ", text)) if len(norm(s)) >= 12]


def words_of(el):
    """Text of an element without citations, figures or other skipped parts."""
    out = [el.text or ""]
    for ch in el:
        tag = ch.tag.rsplit("}", 1)[-1] if isinstance(ch.tag, str) else "xref"
        if tag not in SKIP:
            out.append((" " if tag in ("p", "td", "th", "title", "sec", "break") else "") + words_of(ch))
        out.append(ch.tail or "")
    return "".join(out)


def read_xml(data):
    """A journal article in PubMed Central's XML: (sentences, facts about it)."""
    root = ET.fromstring(data)
    for e in root.iter():
        if isinstance(e.tag, str):
            e.tag = e.tag.rsplit("}", 1)[-1]
    art = root if root.tag == "article" else next(root.iter("article"), root)
    meta, out = art.find(".//front/article-meta"), []
    info = {"doi": None, "title": "", "journal": ""}
    if meta is not None:
        info["doi"] = next((norm_doi(x.text) for x in meta.findall("article-id") if x.get("pub-id-type") == "doi" and x.text), None)
        t = meta.find(".//article-title")
        info["title"] = re.sub(r"\s+", " ", words_of(t)).strip() if t is not None else ""
        j = art.find(".//journal-title")
        info["journal"] = (j.text or "") if j is not None else ""
        out.append(("title", info["title"]))
        for c in meta.findall(".//contrib-group/contrib"):
            nm = c.find(".//name")
            if nm is not None and (c.get("contrib-type") or "author") == "author":
                out.append(("author", " ".join((nm.findtext(x) or "") for x in ("given-names", "surname")).strip() + " (author)"))
        for a in meta.findall("abstract"):
            if a.get("abstract-type") not in ("graphical", "teaser", "toc", "key-points"):
                out += sentences(words_of(a), "abstract")
        for fn in list(meta.iter("fn")) + list(meta.iter("funding-statement")):
            out += sentences(words_of(fn), "disclosure")

    def sec(el, part):
        for ch in el:
            if ch.tag == "sec" or ch.tag in ("ack", "notes", "app", "app-group", "fn-group", "fn", "glossary"):
                name = (ch.findtext("title") or "") + " " + (ch.get("sec-type") or ch.get("fn-type") or "") + (" funding" if ch.tag == "ack" else "")
                sec(ch, "disclosure" if DISCLOSE.search(name) else "conclusion" if CONCL.search(name.strip()) else part)
            elif ch.tag in ("table-wrap", "table-wrap-group"):
                for row in ch.iter("tr"):
                    r = " | ".join(re.sub(r"\s+", " ", words_of(c)).strip() for c in row)
                    if NUM.search(r):
                        out.append(("table", r))
            elif ch.tag not in SKIP and ch.tag not in ("title", "fig", "fig-group"):
                out.extend(sentences(words_of(ch), part))
    for tag in ("body", "back"):
        el = art.find(tag)
        if el is not None:
            sec(el, "body" if tag == "body" else "back")
    return [(p, s) for p, s in out if norm(s)], info


def read_pdf(data):
    if not data or b"%PDF" not in data[:1024]:
        return None
    with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
        f.write(data)
        f.flush()
        try:
            txt = subprocess.run(["pdftotext", "-q", "-enc", "UTF-8", f.name, "-"], capture_output=True, timeout=90).stdout.decode("utf-8", "replace")
        except Exception:
            return None
    pages = [p.split("\n") for p in txt.split("\f")]
    seen = {}
    for p in pages:                      # running heads and footers repeat from page to page
        for ln in {re.sub(r"\d+", "#", x.strip()) for x in p if x.strip()}:
            seen[ln] = seen.get(ln, 0) + 1
    rep = {k for k, v in seen.items() if v >= 3 and v >= 0.3 * len(pages)}
    lines = [x.strip() for p in pages for x in p if x.strip() and not x.strip().isdigit()
             and re.sub(r"\d+", "#", x.strip()) not in rep and not (len(x) < 200 and NOISE.search(x))]
    body = re.sub(r"(\w)- ([a-z])", r"\1\2", " ".join(lines))     # words split across lines
    cut = [m.start() for m in re.finditer(r"\b(references|bibliography|works cited|literature cited)\b", body, re.I)]
    cut = [x for x in cut if x > 0.4 * len(body)]
    if cut:
        body = body[:cut[-1]]
    out, part = [], "body"
    for _, s in sentences(body, "body"):
        if re.match(r"^(abstract|summary)\b", s, re.I):
            part = "abstract"
        elif re.match(r"^(\d+\.? )?(introduction|background|keywords?)\b", s, re.I):
            part = "body"
        elif re.match(r"^(\d+\.? )?(conclusions?|discussion)\b", s, re.I):
            part = "conclusion"
        out.append(("disclosure" if re.search(r"conflicts? of interest|competing interest|funded by|supported by (a )?(the )?grant", s, re.I) else part, s))
    return out if len(out) >= 15 else None


# ---------------------------------------------------------------- fingerprints and differences

PART = {"title": "t", "author": "a", "abstract": "s", "body": "b", "table": "c", "conclusion": "d", "disclosure": "f", "back": "k"}
TRAP = {v: k for k, v in PART.items()}


def h32(t):
    return int.from_bytes(hashlib.blake2b(t.encode(), digest_size=4).digest(), "little")


def fingerprint(sents, words=False):
    """One 4-byte hash per sentence, a 2-byte hash of the sentence with its numbers blanked, and the numbers themselves."""
    ns = [norm(s) for _, s in sents]
    nums = [NUM.findall(s.replace(",", "") if re.search(r"\d,\d{3}", s) else s) for _, s in sents]
    blank = [re.sub(r"[\d\u00b7]+", "#", x) for x in ns]
    fp = {"h": np.array([h32(x) for x in ns], dtype="<u4").tobytes(),
          "s": np.array([h32(x) & 0xFFFF for x in blank], dtype="<u2").tobytes(),
          "n": zlib.compress("\n".join(PART[p] + " ".join(x) for (p, _), x in zip(sents, nums)).encode(), 9), "words": None}
    keep = {i: s[:600] for i, (p, s) in enumerate(sents) if p in ("title", "author") or words and (
            p in ("abstract", "disclosure", "conclusion") or (p in ("body", "table") and STAT.search(s)))}
    if keep:
        fp["words"] = zlib.compress(json.dumps(dict(list(keep.items())[:120])).encode(), 9)
    return fp


def compare(old, sents):
    """What changed between a stored fingerprint and today's sentences. Returns None when nothing did."""
    oh, os_ = np.frombuffer(old["h"], "<u4").tolist(), np.frombuffer(old["s"], "<u2").tolist()
    fp = fingerprint(sents)
    nh, ns = np.frombuffer(fp["h"], "<u4").tolist(), np.frombuffer(fp["s"], "<u2").tolist()
    if oh == nh:
        return None
    raw = zlib.decompress(old["n"]).decode().split("\n")
    opart, onum = [TRAP.get(x[:1], "body") for x in raw], [x[1:] for x in raw]
    who = [h for h, x in zip(oh, opart) if x == "author"], [h for h, (x, _) in zip(nh, sents) if x == "author"]
    swapped = who[0] != who[1] and sorted(who[0]) == sorted(who[1])
    if sorted(oh) == sorted(nh) and not swapped:
        return None                      # same sentences in another order
    kept = {int(k): v for k, v in json.loads(zlib.decompress(old["words"])).items()} if old.get("words") else {}
    oset, nset, edits = set(oh), set(nh), []
    if swapped:
        edits.append({"type": "reordered", "part": "author", "was": None, "numbers_were": [],
                      "now": ", ".join(t.replace(" (author)", "") for x, t in sents if x == "author")[:500]})
    for op, a, b, c_, d in difflib.SequenceMatcher(None, oh, nh, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        lost = [i for i in range(a, b) if oh[i] not in nset]
        new = [j for j in range(c_, d) if nh[j] not in oset]
        for j in list(new):              # same sentence, different number: pair them
            i = next((i for i in lost if os_[i] == ns[j]), None)
            if i is not None:
                was, now = onum[i].split(), NUM.findall(sents[j][1])
                edits.append({"type": "number", "part": sents[j][0], "now": sents[j][1][:500], "was": kept.get(i),
                              "numbers_were": [x for x, y in zip(was, now) if x != y][:12] if len(was) == len(now) else was[:12],
                              "numbers_now": [y for x, y in zip(was, now) if x != y][:12] if len(was) == len(now) else now[:12]})
                lost.remove(i)
                new.remove(j)
        for x in range(max(len(lost), len(new))):
            i, j = (lost[x] if x < len(lost) else None), (new[x] if x < len(new) else None)
            edits.append({"type": "added" if i is None else "removed" if j is None else "reworded", "part": sents[j][0] if j is not None else opart[i],
                          "now": sents[j][1][:500] if j is not None else None, "was": kept.get(i) if i is not None else None,
                          "numbers_were": onum[i].split()[:12] if i is not None and onum[i] else []})
    share = len(edits) / max(len(oh), len(nh), 1)
    return {"edits": edits, "share": round(share, 3), "before": len(oh), "after": len(nh),
            "old_numbers": sorted(" ".join(onum).split()), "new_numbers": sorted(" ".join(x[1:] for x in zlib.decompress(fp["n"]).decode().split("\n")).split())} if edits else None


def judge(d):
    """Sort a change by what it touches. Returns (severity, summary, the edits worth showing)."""
    ed, big = d["edits"], d["share"] > 0.3
    if big:                              # most sentences differ: a new layout or a replaced file. Matched number changes still count.
        ed = [e for e in ed if e["type"] == "number"]
    hits = []
    for e in ed:
        t = (e["now"] or "") + " " + (e["was"] or "")
        if NOISE.search(t) and e["part"] not in ("abstract", "disclosure"):
            continue
        if e["type"] == "number" and (e["part"] in ("abstract", "table", "conclusion") or STAT.search(t)):
            hits.append((3, "A reported number changed", e))
        elif e["was"] and e["now"] and e["part"] in ("abstract", "conclusion", "body") and len(NEG.findall(e["was"])) != len(NEG.findall(e["now"])) \
                and difflib.SequenceMatcher(None, e["was"], e["now"]).ratio() > 0.6:
            hits.append((3, "A finding's direction may have changed", e))
        elif e["part"] == "author":
            hits.append((2, "The order of authors changed", e) if e["type"] == "reordered" else (3, "The author list changed", e))
        elif e["part"] == "disclosure":
            hits.append((2, "A disclosure or funding statement changed", e))
        elif e["part"] in ("abstract", "conclusion") or (e["type"] == "removed" and e["part"] in ("body", "table") and e["numbers_were"]):
            if e["was"] and e["now"] and difflib.SequenceMatcher(None, norm(e["was"]), norm(e["now"])).ratio() > 0.96:
                continue                 # a typo
            hits.append((2, "The abstract or conclusions changed" if e["part"] in ("abstract", "conclusion") else "Text with numbers was removed", e))
        elif STAT.search(t):
            hits.append((2, "A results sentence changed", e))
    if not hits and big:
        a, b = d["old_numbers"], d["new_numbers"]
        same = sum((np.unique(np.array(a + b), return_counts=True)[1] > 1)) if a and b else 0
        close = same >= 0.9 * len(set(a) | set(b))
        return (1, "New layout, same content", []) if close else (2, "The text was largely replaced", d["edits"][:8])
    if not hits:
        return 1, "Minor wording", []
    hits.sort(key=lambda x: -x[0])
    return hits[0][0], hits[0][1], [h[2] for h in hits[:8]]


# ---------------------------------------------------------------- fetching (runs in worker processes)

def grab(url, headers=None, timeout=45, tries=3):
    """(status, bytes, etag). 0 means no answer."""
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/pdf,*/*;q=0.8", **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read(60_000_000), (r.headers.get("ETag") or "")
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and i < tries - 1:
                time.sleep(2 + 4 * i)
                continue
            return e.code, b"", ""
        except Exception:
            if i < tries - 1:
                time.sleep(1 + 2 * i)
    return 0, b"", ""


def do_xml(job):
    k, keep = job
    pid = f"PMC{int(k) // 100}.{int(k) % 100}"
    st, data, _ = grab(f"{S3}/{pid}/{pid}.xml")
    if st != 200:
        return k, st, None, None, None, None
    try:
        sents, info = read_xml(data)
    except Exception:
        return k, -1, None, None, None, None
    return k, 200, sents, info, fingerprint(sents, keep), hashlib.md5(data).hexdigest()


def do_pdf(job):
    k, url, etag, sha, keep = job
    st, data, tag = grab(url, {"If-None-Match": etag} if etag else None, tries=2)
    if st == 304:
        return k, 304, None, None, None, None
    if st != 200:
        return k, st, None, None, None, None
    new = hashlib.md5(data).hexdigest()
    if new == sha:
        return k, 304, None, None, None, None
    sents = read_pdf(data)
    return (k, 200, sents, tag, fingerprint(sents, keep), new) if sents else (k, -1, None, None, None, None)


def do_json(k):
    pid = f"PMC{int(k) // 100}.{int(k) % 100}"
    st, data, _ = grab(f"{S3}/metadata/{pid}.json")
    try:
        return k, st, json.loads(data) if st == 200 else None
    except Exception:
        return k, -1, None


def pooled(pool, fn, jobs, until, ahead=200):
    """Run jobs in worker processes, stopping at a set time without leaving a queue behind."""
    it, live = iter(jobs), set()
    while True:
        while len(live) < ahead and time.time() < until:
            j = next(it, None)
            if j is None:
                break
            live.add(pool.submit(fn, j))
        if not live:
            return
        done, live = cf.wait(live, timeout=120, return_when=cf.FIRST_COMPLETED)
        for f in done:
            try:
                yield f.result()
            except Exception:
                pass
        if not done and time.time() > until + 180:
            return


# ---------------------------------------------------------------- database helpers

def kv(c, k, d=None):
    r = c.execute("SELECT v FROM dr_kv WHERE k=?", (k,)).fetchone()
    return d if r is None else r[0] if isinstance(r[0], bytes) else json.loads(r[0])


def put(c, k, v):
    c.execute("INSERT OR REPLACE INTO dr_kv VALUES(?,?)", (k, v if isinstance(v, bytes) else json.dumps(v)))
    c.commit()


def tally(c, what, n=1):
    c.execute("INSERT INTO dr_day VALUES(?,?,?) ON CONFLICT(day,what) DO UPDATE SET n=n+excluded.n", (today(), what, n))


def announced(doi, since=None):
    """Does Crossref list a notice right now? With `since`, only a notice from about then or later counts, so an old
    correction doesn't excuse a new edit. If Crossref can't be reached, say yes, so nothing is reported on a guess."""
    if not doi:
        return False
    d = crossref("works/" + urllib.parse.quote(doi, safe="/"))
    if not d:
        return True
    m = d["message"]
    ups = m.get("updated-by") or []
    if since:
        cut = (datetime.date.fromisoformat(since[:10]) - datetime.timedelta(days=45)).isoformat()
        ups = [u for u in ups if ((u.get("updated") or {}).get("date-time") or "9999")[:10] >= cut]
    return bool(ups) or bool(re.match(r"[\W_]*(retracted|withdrawn|removed)\b", " ".join(m.get("title") or []), re.I))


def report(c, doi, k, sev, summary, detail, evidence):
    key = "deep-" + hashlib.md5((k + summary + json.dumps(detail, sort_keys=True)).encode()).hexdigest()[:10]
    if not c.execute("SELECT 1 FROM dr_found WHERE key=?", (key,)).fetchone():
        c.execute("INSERT INTO dr_found(doi,day,severity,summary,detail,evidence,key) VALUES(?,?,?,?,?,?,?)",
                  (doi or f"no-doi:PMC{int(k) // 100}", today(), sev, summary, json.dumps(detail), json.dumps(evidence), key))


def show(e):
    out = []
    for x in e:
        if x["type"] == "number":
            out.append(f"[{x['part']}] {', '.join(x['numbers_were']) or 'no number'} \u2192 {', '.join(x['numbers_now']) or 'no number'} in: {x['now']}")
        else:
            was = x["was"] or ("(sentence with " + ", ".join(x["numbers_were"]) + ")" if x["numbers_were"] else None)
            out.append(f"[{x['part'] or 'text'}] " + (f"was: {was} " if was else "") + (f"now: {x['now']}" if x["now"] else "now: removed"))
    return out


# ---------------------------------------------------------------- layer 1: the archive's daily list

def list_dates():
    st, data, _ = grab(f"{S3}/?list-type=2&delimiter=/&prefix=" + urllib.parse.quote(INV))
    return sorted(re.findall(r"<Prefix>[^<]*?/(\d{4}-\d\d-\d\dT[\d-]+Z)/</Prefix>", data.decode())) if st == 200 else []


def load_list(date):
    """One day's list as two arrays: paper id (number * 100 + version) and a short checksum. None if any part is missing."""
    st, data, _ = grab(f"{S3}/{INV}{date}/manifest.json")
    if st != 200:
        return None
    ids, sums = [], []
    for f in json.loads(data).get("files", []):
        st, raw, _ = grab(f"{S3}/{f['key']}", timeout=300)
        if st != 200:
            return None
        a, b = [], []
        for row in csv.reader(io.TextIOWrapper(gzip.GzipFile(fileobj=io.BytesIO(raw)), "utf-8")):
            pid = tag = None
            for x in row:                # column order isn't documented consistently, so go by what each value looks like
                if x.startswith("metadata/PMC"):
                    pid = x[12:].rsplit(".json", 1)[0]
                elif len(x.strip('"')) >= 32 and re.match(r'^"?[0-9a-f]{32}', x):
                    tag = x.strip('"')[:8]
            if pid and tag:
                try:
                    n, v = pid.split(".")
                    a.append(int(n) * 100 + min(int(v), 99))
                    b.append(int(tag, 16))
                except ValueError:
                    pass
        ids.append(np.array(a, "<i8"))
        sums.append(np.array(b, "<u4"))
    if not ids or not sum(map(len, ids)):
        return None
    i, s = np.concatenate(ids), np.concatenate(sums)
    o = np.argsort(i, kind="stable")
    return i[o], s[o]


def save_list(c, date, i, s):
    c.execute("DELETE FROM dr_kv WHERE k LIKE 'list_%'")
    n = 1_000_000
    for x in range(0, len(i), n):
        c.execute("INSERT INTO dr_kv VALUES(?,?)", (f"list_i_{x // n:03d}", zlib.compress(i[x:x + n].tobytes(), 3)))
        c.execute("INSERT INTO dr_kv VALUES(?,?)", (f"list_s_{x // n:03d}", s[x:x + n].tobytes()))
    put(c, "list_date", date)


def saved_list(c):
    g = lambda p: [r[0] for r in c.execute("SELECT v FROM dr_kv WHERE k LIKE ? ORDER BY k", (p,))]
    a, b = g("list_i_%"), g("list_s_%")
    return (np.concatenate([np.frombuffer(zlib.decompress(x), "<i8") for x in a]), np.concatenate([np.frombuffer(x, "<u4") for x in b])) if a else None


def archive_list(c):
    """Compare today's list with the last one read. Returns (all ids, changed ids, new ids)."""
    dates = list_dates()
    if not dates:
        log("deepread: the archive's list could not be reached")
        old = saved_list(c)
        return (old[0] if old else np.array([], "<i8")), [], []
    old, last = saved_list(c), kv(c, "list_date")
    if last == dates[-1]:
        return old[0], [], []
    first = old is None
    if first:
        last, old = dates[0], load_list(dates[0])     # up to 30 days back
    new = load_list(dates[-1])
    if new is None or old is None:
        log("deepread: a list was incomplete; trying again tomorrow")
        return (old[0] if old else np.array([], "<i8")), [], []
    if len(new[0]) < 0.97 * len(old[0]):
        log(f"deepread: today's list has {len(new[0]):,} papers against {len(old[0]):,}; treated as a faulty list and ignored")
        return old[0], [], []
    both, oi, ni = np.intersect1d(old[0], new[0], return_indices=True)
    changed = both[old[1][oi] != new[1][ni]].tolist()
    added, gone = np.setdiff1d(new[0], old[0]).tolist(), np.setdiff1d(old[0], new[0])
    now_papers = np.unique(new[0] // 100)
    gone = gone[~np.isin(gone // 100, now_papers)].tolist()      # skip papers that still have another version there
    for k in gone:
        c.execute("INSERT OR IGNORE INTO dr_gone VALUES(?,?,NULL)", (str(k), today()))
    save_list(c, dates[-1], *new)
    tally(c, "archive_changed", len(changed))
    tally(c, "archive_removed", len(gone))
    put(c, "archive", {"papers": int(len(now_papers)), "from": last[:10], "to": dates[-1][:10], "changed": len(changed), "added": len(added), "removed": len(gone)})
    log(f"deepread: {len(now_papers):,} archived papers compared, {last[:10]} to {dates[-1][:10]}: {len(changed):,} changed, {len(added):,} added, {len(gone):,} removed")
    return new[0], changed, added


def lookup_pmc(k):
    d = openalex("works", filter=f"ids.pmcid:PMC{int(k) // 100}", select="doi,title,primary_location", **{"per-page": "1"})
    r = (d or {}).get("results") or []
    return (norm_doi(r[0].get("doi")), r[0].get("title"), ((r[0].get("primary_location") or {}).get("source") or {}).get("display_name")) if r else (None, None, None)


def removed(c, until):
    """Papers no longer on the list. Confirm with a direct request, then check for a notice."""
    rows = c.execute("SELECT k FROM dr_gone WHERE looked IS NULL ORDER BY first DESC LIMIT 1500").fetchall()
    found = []
    for (k,) in rows:
        if time.time() > until:
            break
        _, st, _ = do_json(k)
        if st not in (403, 404):
            if st == 200:
                c.execute("DELETE FROM dr_gone WHERE k=?", (k,))
            continue
        doi, title, journal = c.execute("SELECT doi, NULL, journal FROM dr_doc WHERE k=? AND doi IS NOT NULL", (k,)).fetchone() or lookup_pmc(k)
        c.execute("UPDATE dr_gone SET looked=? WHERE k=?", (today(), k))
        if doi and not announced(doi):
            found.append((k, doi, title, journal))
    by = {}
    for r in found:
        by.setdefault(r[3], []).append(r)
    for journal, rs in by.items():
        for k, doi, title, _ in rs:
            report(c, doi, k, 1 if len(rs) >= BULK else 2, "Paper removed from PubMed Central with no notice",
                   {"title": title, "journal": journal, "removed_with_it_from_the_same_journal": len(rs) - 1},
                   {"doi_link": f"https://doi.org/{doi}", "pmc_link": f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{int(k) // 100}/",
                    "before_approving": "a license change or duplicate record can also cause this; check whether the journal's own page is still there"})
    c.commit()
    log(f"deepread: {len(rows)} removals looked up, {len(found)} without a notice")


# ---------------------------------------------------------------- layer 2: archive papers we have fingerprinted

def store(c, k, lane, sents, info, fp, sha, cites=None):
    c.execute("""INSERT INTO dr_doc(k,lane,doi,cites,journal,state,added,checked,sha,h,s,n,words) VALUES(?,?,?,?,?,'ok',?,?,?,?,?,?,?)
                 ON CONFLICT(k) DO UPDATE SET doi=COALESCE(excluded.doi,doi), journal=excluded.journal, state='ok', checked=excluded.checked,
                 sha=excluded.sha, h=excluded.h, s=excluded.s, n=excluded.n, words=excluded.words, fails=0""",
              (k, lane, info["doi"], cites, info["journal"], today(), today(), sha, fp["h"], fp["s"], fp["n"], fp["words"]))


def wants_words(c, cites):
    lim = kv(c, "words_at", 0)
    return bool(cites) and cites >= lim


def changed_papers(c, pool, changed, until):
    """Papers whose archive record changed: reread the ones we know, and check the rest for a quiet retraction flag."""
    have = {r[0]: r[1] for r in c.execute("SELECT k, cites FROM dr_doc WHERE lane='P' AND h IS NOT NULL")}
    ours = [str(k) for k in changed if str(k) in have]
    rest = [str(k) for k in changed if str(k) not in have]
    queue = kv(c, "todo_changed", [])
    ours = list(dict.fromkeys(queue + ours))
    done, edits = set(), 0
    for k, st, sents, info, fp, sha in pooled(pool, do_xml, [(k, wants_words(c, have.get(k))) for k in ours], until):
        done.add(k)
        if st != 200:
            continue
        r = c.execute("SELECT sha, h, s, n, words, doi, checked FROM dr_doc WHERE k=?", (k,)).fetchone()
        if r is None or r[0] == sha:
            continue
        d = compare(dict(zip(("h", "s", "n", "words"), r[1:5])), sents)
        if d:
            sev, summary, best = judge(d)
            tally(c, "edited_minor" if sev < 2 else "edited_major")
            doi = info["doi"] or r[5]
            if sev >= 2:
                if announced(doi, r[6]):
                    tally(c, "edited_announced")
                else:
                    edits += 1
                    report(c, doi, k, sev, summary + " with no notice", {"title": info["title"], "journal": info["journal"], "what_changed": show(best),
                           "sentences_changed": len(d["edits"]), "sentences_in_paper": d["after"]},
                           {"doi_link": f"https://doi.org/{doi}" if doi else None, "current_text": f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{int(k) // 100}/"})
        store(c, k, "P", sents, info, fp, sha)
        if len(done) % 200 == 0:
            c.commit()
    put(c, "todo_changed", [k for k in ours if k not in done][:50000])
    flags = 0
    for k, st, m in pooled(pool, do_json, rest[:40000], until):
        if m and m.get("is_retracted") in (True, "true", "yes", "Y", 1):
            doi = norm_doi(m.get("doi"))
            if doi and not announced(doi):
                flags += 1
                report(c, doi, k, 2, "PubMed Central marks this paper retracted, but Crossref has no notice", {"title": m.get("title"), "journal": m.get("citation")},
                       {"doi_link": f"https://doi.org/{doi}", "pmc_link": f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{int(k) // 100}/"})
    c.commit()
    log(f"deepread: reread {len(done):,} changed papers ({edits} meaningful edits with no notice); {flags} retraction flags with no notice")


def baseline(c, pool, jobs, until, label):
    n = 0
    cites = {k: x for k, x in jobs}
    if os.path.getsize(os.path.join(STATE_DIR, "text.sqlite")) > MAX_BYTES:
        log(f"deepread: {label}: skipped, the database is at its size limit")
        return 0
    for k, st, sents, info, fp, sha in pooled(pool, do_xml, [(k, wants_words(c, x)) for k, x in jobs], until):
        if st == 200:
            store(c, k, "P", sents, info, fp, sha, cites.get(k))
            n += 1
        elif st in (403, 404, -1):
            c.execute("UPDATE dr_doc SET state='none', checked=? WHERE k=?", (today(), k))
        if n % 500 == 499:
            c.commit()
    c.commit()
    log(f"deepread: {label}: {n:,} papers fingerprinted")
    return n


def build_lists(c, ids, until):
    """Which papers to watch closely. Most-cited in every field: in the archive if possible, otherwise from the web."""
    common.Budget(max(1, (until - time.time()) / 60))

    def newest(pmc):                        # ids are sorted, so the last version of a paper sits just before the next paper
        i = int(np.searchsorted(ids, (pmc + 1) * 100)) - 1
        return int(ids[i]) if i >= 0 and ids[i] // 100 == pmc else None
    for lane, flt, cap in (("P", f"{KINDS},{TOP},has_pmcid:true", ARCHIVE_MAX), ("W", f"{KINDS},{TOP},has_pmcid:false,open_access.is_oa:true", WEB_MAX)):
        st = kv(c, "walk_" + lane) or {"cursor": "*", "n": 0, "on": today()}
        if not st["cursor"] and st["on"] < (datetime.date.today() - datetime.timedelta(days=90)).isoformat():
            st = {"cursor": "*", "n": 0, "on": today()}
        if lane == "P" and not len(ids):
            continue
        while st["cursor"] and st["n"] < cap and time.time() < until - 5:
            d = openalex("works", filter=flt, select="doi,ids,cited_by_count,best_oa_location", sort="cited_by_count:desc", cursor=st["cursor"], **{"per-page": "200"})
            if not d:
                break
            for w in d["results"]:
                doi, cites = norm_doi(w.get("doi")), w.get("cited_by_count") or 0
                if lane == "P":
                    m = re.search(r"(\d+)/?$", (w.get("ids") or {}).get("pmcid") or "")
                    k = newest(int(m.group(1))) if m else None
                    if k:
                        c.execute("""INSERT INTO dr_doc(k,lane,doi,cites,state,added) VALUES(?,'P',?,?,'new',?)
                                     ON CONFLICT(k) DO UPDATE SET cites=excluded.cites, doi=COALESCE(doi,excluded.doi)""", (str(k), doi, cites, today()))
                        st["n"] += 1
                else:
                    u = (w.get("best_oa_location") or {}).get("pdf_url")
                    if u:
                        c.execute("INSERT INTO dr_doc(k,lane,doi,cites,url,state,added) VALUES(?,'W',?,?,?,'new',?) ON CONFLICT(k) DO UPDATE SET cites=excluded.cites, url=excluded.url",
                                  ("w:" + doi, doi, cites, u, today()))
                        st["n"] += 1
            st["cursor"] = (d.get("meta") or {}).get("next_cursor") if d["results"] else None
            put(c, "walk_" + lane, st)
    r = c.execute("SELECT cites FROM dr_doc WHERE cites IS NOT NULL ORDER BY cites DESC LIMIT 1 OFFSET ?", (KEEP_WORDS,)).fetchone()
    put(c, "words_at", r[0] if r else 0)


# ---------------------------------------------------------------- layer 3: PDFs on the web

def web(c, pool, until):
    """Rereads that are due come first, then papers not read yet, taking turns between websites so none is hit hard."""
    if not kv(c, "outage_fixed"):            # one-time: Springer Nature's outage (Dec. 24-29, 2026) was counted against its papers
        c.execute("""UPDATE dr_doc SET fails=0, checked='2000-01-01', state=CASE WHEN h IS NULL THEN 'new' ELSE state END WHERE lane='W' AND fails>0
                     AND (url LIKE '%nature.com%' OR url LIKE '%springer%' OR url LIKE '%biomedcentral%')""")
        put(c, "outage_fixed", 1)
    due = (datetime.date.today() - datetime.timedelta(days=WEB_GAP)).isoformat()
    host = lambda u: urllib.parse.urlsplit(u).netloc.lower()
    tried = {}
    for u, st in c.execute("SELECT url, state FROM dr_doc WHERE lane='W' AND checked IS NOT NULL"):
        a = tried.setdefault(host(u), [0, 0])
        a[0] += 1
        a[1] += st == "blocked"
    shut = {h for h, (n, b) in tried.items() if n >= 40 and b >= 0.95 * n}
    rows = c.execute("""SELECT k, url, etag, sha, cites, pend IS NOT NULL FROM dr_doc WHERE lane='W' AND fails<4 AND
                        ((state='ok' AND (checked<? OR (pend IS NOT NULL AND checked<?))) OR state='new' OR (state='blocked' AND checked<?))
                        ORDER BY pend IS NOT NULL DESC, state='ok' DESC, checked, cites DESC LIMIT 60000""",
                     (due, today(), (datetime.date.today() - datetime.timedelta(days=45)).isoformat())).fetchall()
    lanes = {}
    for r in rows:
        if host(r[1]) not in shut:
            lanes.setdefault(host(r[1]), []).append(r)
    # due rereads keep their place at the front of each site's line
    jobs, i = [], 0
    while lanes:
        for h in list(lanes):
            jobs += [(r[0], r[1], r[2], r[3], wants_words(c, r[4])) for r in lanes[h][i * 2:i * 2 + 2]]
            if len(lanes[h]) <= (i + 1) * 2:
                del lanes[h]
        i += 1
    n = {"read": 0, "same": 0, "blocked": 0, "pending": 0, "confirmed": 0}
    for k, st, sents, tag, fp, sha in pooled(pool, do_pdf, jobs, until, ahead=120):
        if st == 304:
            n["same"] += 1
            c.execute("UPDATE dr_doc SET checked=?, pend=NULL, fails=0 WHERE k=?", (today(), k))
        elif st >= 500:
            n["blocked"] += 1                # the site is down: that says nothing about the paper, so just try again next run
        elif st != 200:
            n["blocked"] += st in (401, 403, 429, 0)
            c.execute("UPDATE dr_doc SET checked=?, fails=fails+1, state=CASE WHEN h IS NULL THEN 'blocked' ELSE state END WHERE k=?", (today(), k))
        else:
            n["read"] += 1
            r = c.execute("SELECT h, s, n, words, pend, doi, added FROM dr_doc WHERE k=?", (k,)).fetchone()
            d = compare(dict(zip(("h", "s", "n", "words"), r[:4])), sents) if r and r[0] else None
            if d is None:
                c.execute("UPDATE dr_doc SET state='ok', checked=?, sha=?, etag=?, h=?, s=?, n=?, words=?, pend=NULL, fails=0 WHERE k=?",
                          (today(), sha, tag, fp["h"], fp["s"], fp["n"], fp["words"], k))
            else:
                mark = hashlib.md5(fp["h"]).hexdigest()
                if r[4] != mark:             # first sighting: look again on another day before believing it
                    n["pending"] += 1
                    c.execute("UPDATE dr_doc SET pend=?, checked=?, etag=NULL, sha=NULL, fails=fails+1 WHERE k=?", (mark, today(), k))
                else:
                    sev, summary, best = judge(d)
                    tally(c, "edited_minor" if sev < 2 else "edited_major")
                    if sev >= 2 and not announced(r[5], r[6]):
                        n["confirmed"] += 1
                        url = c.execute("SELECT url FROM dr_doc WHERE k=?", (k,)).fetchone()[0]
                        report(c, r[5], k, sev, summary + " with no notice", {"what_changed": show(best), "sentences_changed": len(d["edits"]),
                               "sentences_in_paper": d["after"], "seen_on": "two visits"}, {"doi_link": f"https://doi.org/{r[5]}", "current_text": url})
                    c.execute("UPDATE dr_doc SET checked=?, sha=?, etag=?, h=?, s=?, n=?, words=?, pend=NULL, fails=0 WHERE k=?",
                              (today(), sha, tag, fp["h"], fp["s"], fp["n"], fp["words"], k))
        if sum(n.values()) % 200 == 0:
            c.commit()
    c.commit()
    log(f"deepread: web PDFs: {n}; {len(shut)} sites skipped because they block nearly every visit")


# ---------------------------------------------------------------- run

def open_db():
    c = sqlite3.connect(os.path.join(STATE_DIR, "text.sqlite"), timeout=120)
    c.executescript(SCHEMA)
    return c


def run(minutes):
    if not shutil.which("pdftotext"):
        subprocess.run("sudo apt-get install -y -qq poppler-utils", shell=True, capture_output=True, timeout=300)
    c, t0 = open_db(), time.time()
    at = lambda share: t0 + 60 * minutes * share
    ids, changed, added = archive_list(c)
    build_lists(c, ids, at(0.15))
    with cf.ProcessPoolExecutor(int(os.environ.get("DEEP_WORKERS", "24")), mp_context=mp.get_context("spawn")) as pool:
        common.Budget(max(1, minutes))
        changed_papers(c, pool, changed, at(0.35))
        removed(c, at(0.4))
        fresh = kv(c, "todo_fresh", []) + [str(k) for k in added[::-1]]
        fresh = list(dict.fromkeys(fresh))[:FRESH_PER_DAY * 5]
        n = baseline(c, pool, [(k, None) for k in fresh[:FRESH_PER_DAY]], at(0.48), "new papers")
        put(c, "todo_fresh", fresh[n:] if n < FRESH_PER_DAY else fresh[FRESH_PER_DAY:])
        todo = c.execute("SELECT k, cites FROM dr_doc WHERE lane='P' AND state='new' ORDER BY cites DESC LIMIT 60000").fetchall()
        baseline(c, pool, todo, at(0.65), "most-cited papers in the archive")
        web(c, pool, at(0.97))
    old = (datetime.date.today() - datetime.timedelta(days=FRESH_DAYS)).isoformat()
    c.execute("DELETE FROM dr_doc WHERE lane='P' AND cites IS NULL AND added<?", (old,))
    c.commit()
    log("deepread: " + json.dumps(stats(c)))


def stats(c):
    q = lambda s: c.execute(s).fetchone()[0] or 0
    a = kv(c, "archive") or {}
    return {"archive": a, "fingerprinted": q("SELECT COUNT(*) FROM dr_doc WHERE h IS NOT NULL"),
            "archive_papers_read": q("SELECT COUNT(*) FROM dr_doc WHERE lane='P' AND h IS NOT NULL"), "web_papers_read": q("SELECT COUNT(*) FROM dr_doc WHERE lane='W' AND h IS NOT NULL"),
            "reread": q("SELECT COUNT(*) FROM dr_doc WHERE h IS NOT NULL AND checked>added"),
            "last_30d": dict(c.execute("SELECT what, SUM(n) FROM dr_day WHERE day>=date('now','-30 day') GROUP BY what").fetchall()),
            "flagged": q("SELECT COUNT(*) FROM dr_found WHERE severity>=2")}


def hand_over(core, log_change):
    """Called by the wide watch once this has finished: pass the findings to the review list."""
    c = open_db()
    n = 0
    for i, doi, sev, summary, detail, evidence, key in c.execute("SELECT id, doi, severity, summary, detail, evidence, key FROM dr_found WHERE sent=0").fetchall():
        d = json.loads(detail)
        if d.get("title"):
            core.execute("INSERT OR IGNORE INTO titles(doi,title) VALUES(?,?)", (doi, d["title"][:500]))
        n += bool(log_change(core, doi, "deep", sev, summary, d, json.loads(evidence), key))
        c.execute("UPDATE dr_found SET sent=1 WHERE id=?", (i,))
    core.commit()
    c.commit()
    s = stats(c)
    c.close()
    return n, s


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 60)
