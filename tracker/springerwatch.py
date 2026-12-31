"""Springer Nature watch: did the text of any paper change while the publisher's sites were down (Dec. 24-29, 2026)?

BEFORE  PubMed Central's copy of the paper. Springer doesn't run it. A copy is used only if the archive's own file date is
        earlier than the outage, so it can't have been altered during or after it.
        If there is none, the Wayback Machine's last real copy of the paper's own page from before the outage. That also covers
        what paywalled papers show the public: title, abstract, disclosures. Many of its newest copies of nature.com are only
        a robot check ("Client Challenge"), so its index is asked for the newest one big enough to be a paper.
AFTER   The paper's page on nature.com or link.springer.com today.

Every sentence of the earlier copy is looked for in today's page. A sentence that is missing is reported only if a near twin
stands in its place with a different number, a "not" gained or lost, or other wording. Rules that keep false alarms out:
  * It must look the same on two visits at least two days apart, because the sites are coming back in stages.
  * Papers posted early are skipped: Springer says on the page that those will be replaced by the final version.
  * Papers with a correction or retraction on record, at Crossref or on the page, are skipped: that change was announced.
  * Sentences with formulas, and all tables, are left out: the two sites draw them differently.
  * If more than 2% of papers show a difference, it is a pattern in how the sites are built, and everything is held.
A difference shows only that the two copies disagree. The Wayback Machine is then asked for a copy of the page from before
the outage. Only if that copy still had the old sentence does the finding say the page changed since then.
Findings go to the private review list. Only counts are published (data/integrity/springer.json).

Usage: python springerwatch.py MINUTES
"""
import concurrent.futures as cf
import datetime
import difflib
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

import common
import deepread
import pagewatch
from common import Budget, db, kv_get, kv_set, log, norm_doi, now_iso, openalex, today

SITE = os.environ.get("TRACKER_SITE_DATA", "data/integrity")
OUTAGE = "2026-12-24"
LIST_MAX = int(os.environ.get("SW_LIST", "40000"))
CLOSED_MAX = int(os.environ.get("SW_CLOSED", "10000"))      # paywalled papers, public parts only, Wayback copies
WORKERS = int(os.environ.get("SW_WORKERS", "3"))       # with the pause below, about one page a second in all
PAUSE = float(os.environ.get("SW_PAUSE", "2.5"))
AGAIN_DAYS = 2
HOLD_SHARE, HOLD_MIN = 0.02, 25
FILTER = ("primary_location.source.host_organization_lineage:P4310319965,has_pmcid:true,open_access.is_oa:true,"
          "type:article|review,is_retracted:false")
CLOSED = "primary_location.source.host_organization_lineage:P4310319965,open_access.is_oa:false,has_doi:true,type:article|review,is_retracted:false"
MATH = " zmathz "
WB = os.environ.get("SW_WAYBACK", "https://web.archive.org")
REAL_PAGE = 15000                                      # compressed size; Nature's robot check is about 2,500
SKIP_SECTIONS = re.compile(r"^(references|rights|about this|author info|additional info|supplementary|similar|further reading|extended data|comments|change history|associated content|inline recommendations|similar content)", re.I)
EARLY = re.compile(r"replaced automatically by the final version of record|unedited version of (this|the) manuscript", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS main.sw(doi TEXT PRIMARY KEY, pmc INTEGER, cites INTEGER, state TEXT, checked TEXT, before_date TEXT,
  sentences INTEGER, absent INTEGER, mark TEXT, first TEXT, strikes INTEGER DEFAULT 0, fails INTEGER DEFAULT 0, finding TEXT, sent INTEGER DEFAULT 0) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS main.sw_due ON sw(state, cites);
"""


# ---------------------------------------------------------------- reading the two copies

def read_before(data):
    """The archive's copy as sentences, with formulas swapped for a marker."""
    root = ET.fromstring(data)
    for e in root.iter():
        if isinstance(e.tag, str) and e.tag.rsplit("}", 1)[-1] in ("inline-formula", "disp-formula", "disp-formula-group", "math"):
            tail = e.tail
            e.clear()
            e.text, e.tail = MATH, tail
    sents, info = deepread.read_xml(ET.tostring(root))
    info["early"] = bool(EARLY.search(" ".join(root.itertext())[:20000]))
    return [(p, s) for p, s in sents if p not in ("table", "author", "title", "back")], info


class Page(HTMLParser):
    """Running text of a paper on nature.com or link.springer.com (both use the same page design)."""
    VOID = {"br", "img", "hr", "input", "meta", "link", "source", "wbr", "col", "area", "base", "embed", "track", "param"}
    BLOCK = {"p", "div", "li", "section", "h2", "h3", "h4", "dt", "dd", "br"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.skip, self.out, self.sections, self.keep, self.all = [], 0, [], [], 0, []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag in self.VOID:
            if tag == "br":
                self.out.append(" ")
            return
        math = "mathjax" in cls or "c-article-equation" in cls or tag == "math"
        skip = math or tag in ("script", "style", "figure", "table", "noscript", "button", "svg", "h2", "h3", "h4") or \
            (tag == "a" and "#" in (a.get("href") or ""))
        keep = tag == "section" and bool(a.get("data-title"))
        if keep:
            self.sections.append(a["data-title"])
            self.out.append("\x00" + a["data-title"] + "\x01")
        if math and not self.skip:
            self.out.append(MATH)
        if tag in self.BLOCK and not self.skip:
            self.out.append(" ")
        self.stack.append((tag, skip, keep))
        self.skip += skip
        self.keep += keep

    def handle_endtag(self, tag):
        if tag in self.VOID or not any(t == tag for t, _, _ in self.stack):
            return
        while self.stack:
            t, skip, keep = self.stack.pop()
            self.skip -= skip
            self.keep -= keep
            if t == tag:
                break
        if tag in self.BLOCK and not self.skip:
            self.out.append(" ")

    def handle_data(self, d):
        if self.keep and not self.skip:
            self.out.append(d)


def read_after(raw):
    t = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    p = Page()
    p.feed(t)
    p.close()
    text, sents = "", []
    for chunk in "".join(p.out).split("\x00")[1:]:
        name, body = chunk.split("\x01", 1) if "\x01" in chunk else ("", chunk)
        body = re.sub(r"\s+", " ", body).strip()
        text += " " + body
        if not SKIP_SECTIONS.search(name):
            part = "abstract" if name.lower() in ("abstract", "summary") else "disclosure" if deepread.DISCLOSE.search(name) else \
                "conclusion" if deepread.CONCL.search(name) else "body"
            sents += deepread.sentences(body, part)
    text = text.strip()
    plain = re.sub(r"<[^>]+>", " ", t)
    vor = re.search(r"version of record\s*:?\s*(\d{1,2} \w+ \d{4})", html.unescape(re.sub(r"\s+", " ", plain)), re.I)
    return {"text": text, "sents": sents, "sections": p.sections, "early": bool(EARLY.search(plain)),
            "corrected": bool(re.search(r"c-article-change-list|(author|publisher) correction to this article|data-test=.retracted", t, re.I)),
            "vor": vor.group(1) if vor else None, "article": "citation_title" in t or "citation_doi" in t}


# ---------------------------------------------------------------- comparing

def numbers(s):
    return deepread.NUM.findall(re.sub(r"(?<=\d),(?=\d{3}\b)", "", s))


def compare(before, after_text):
    """(sentences checked, how many are absent, what changed)."""
    whole = deepread.norm(after_text)
    usable = [(p, s) for p, s in before if "zmathz" not in s and len(deepread.norm(s)) >= 25]
    gone = [(p, s) for p, s in usable if deepread.norm(s).rstrip(".") not in whole]
    if not usable:
        return 0, 0, []
    had = {deepread.norm(s) for _, s in before}
    joined = "".join(deepread.norm(s) for _, s in before)
    new = [s for _, s in deepread.sentences(after_text, "x") if "zmathz" not in s and deepread.norm(s) not in had and deepread.norm(s) not in joined]
    edits, used = [], set()
    if len(gone) <= 0.35 * len(usable):                    # beyond that the pages are laid out too differently to compare
        for p, s in gone:
            a = deepread.norm(s)
            best, score = None, 0.8
            for i, t in enumerate(new):
                if i in used or abs(len(t) - len(s)) > 0.4 * len(s) + 20:
                    continue
                m = difflib.SequenceMatcher(None, a, deepread.norm(t), autojunk=False)
                if m.real_quick_ratio() > score and m.quick_ratio() > score and m.ratio() > score:
                    best, score = i, m.ratio()
            if best is None:
                continue
            t = new[best]
            used.add(best)
            x, y = numbers(s), numbers(t)
            if len(x) == len(y) and x != y:
                kind = "number"
            elif len(deepread.NEG.findall(s)) != len(deepread.NEG.findall(t)):
                kind = "direction"
            elif score < 0.97:
                kind = "wording"
            else:
                continue                                   # a stray symbol, a citation number, a footnote sign
            edits.append({"type": kind, "part": p, "was": s[:500], "now": t[:500],
                          "numbers_were": [i for i, j in zip(x, y) if i != j][:12] if kind == "number" else [],
                          "numbers_now": [j for i, j in zip(x, y) if i != j][:12] if kind == "number" else []})
    order = {"number": 0, "direction": 1, "wording": 2}
    return len(usable), len(gone), sorted(edits, key=lambda e: order[e["type"]])


def verdict(edits):
    kinds = {e["type"] for e in edits}
    if "number" in kinds:
        return 3, "A reported number differs from the copy archived before the outage"
    if any(e["type"] == "direction" and e["part"] != "disclosure" for e in edits):
        return 3, "A finding's direction may differ from the copy archived before the outage"
    if any(e["part"] == "disclosure" for e in edits):
        return 2, "A disclosure or funding statement differs from the copy archived before the outage"
    return 2, "Wording differs from the copy archived before the outage"


# ---------------------------------------------------------------- fetching

def page_url(doi):
    return f"https://www.nature.com/articles/{doi.split('/', 1)[1]}" if doi.startswith(("10.1038/", "10.1057/s")) else f"https://link.springer.com/article/{doi}"


def archive_copy(pmc):
    """The newest version PubMed Central holds: (status, xml, date of that file)."""
    st, body, _ = deepread.grab(f"{deepread.S3}/?list-type=2&prefix=PMC{pmc}.")
    if st != 200:
        return st, None, None
    files = [(int(v), key, when) for key, v, when in
             re.findall(rf"<Key>(PMC{pmc}\.(\d+)/PMC{pmc}\.\d+\.xml)</Key><LastModified>([^<]+)</LastModified>", body.decode("utf-8", "replace"))]
    if not files:
        return 404, None, None
    _, key, when = max(files)
    if when[:10] >= OUTAGE:
        return 200, None, when
    st, data, _ = deepread.grab(f"{deepread.S3}/{key}")
    return st, data if st == 200 else None, when


def wayback_copy(url):
    """The newest real copy of a page from before the outage: (status, what it said, when). Status 0: ask again later."""
    q = urllib.parse.urlencode({"url": url.split("//", 1)[1], "to": "20261223235959", "filter": "statuscode:200", "fl": "timestamp,length",
                                "collapse": "timestamp:8", "limit": "-60"})
    st, _, _, body = pagewatch.http(f"{WB}/cdx/search/cdx?{q}", accept="text/plain", timeout=60)
    if st != "ok":
        return 0, None, None
    rows = [x.split() for x in body.decode("utf-8", "replace").splitlines()]
    good = [r[0] for r in rows if len(r) == 2 and r[1].isdigit() and int(r[1]) >= REAL_PAGE]
    for ts in good[:-3:-1]:                                # the newest, or the one before it
        time.sleep(PAUSE)
        st, _, _, body = pagewatch.http(f"{WB}/web/{ts}id_/{url}", max_bytes=6_000_000, timeout=60)
        if st == "ok":
            a = read_after(body)
            if a["article"]:
                return 200, a, ts
    return 0 if good else 404, None, None


def look(row):
    """One paper: (doi, state, facts). States: same, differs, early, corrected, no-copy, copy-too-new, unreadable, down."""
    doi, pmc = row
    st, xml, when = archive_copy(pmc) if pmc else (404, None, None)
    if xml is None and st not in (200, 403, 404):
        return doi, "down", {}
    before, info, source = [], {"title": None, "early": False}, "PubMed Central"
    if xml:
        try:
            before, info = read_before(xml)
        except Exception:
            pass
    if info["early"]:
        return doi, "early", {"before": when}
    if len(before) < 15:
        st, old, ts = wayback_copy(page_url(doi))
        if not old:
            return doi, "down" if st == 0 else "no-copy", {}
        if old["early"]:
            return doi, "early", {"before": ts}
        before, when, source = old["sents"], f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}", "Wayback Machine"
        if len(before) < 3:
            return doi, "no-copy", {"before": when}
    time.sleep(PAUSE)
    st, code, final, body = pagewatch.http(page_url(doi), max_bytes=6_000_000, timeout=45)
    if st == "missing":
        # Some older papers live at an address that differs from their DOI (nenergy.2016.24 is at nenergy201624),
        # so a page is missing only if the address on the DOI's own record is gone too.
        rec = common.crossref("works/" + urllib.parse.quote(doi, safe="/"))
        home = ((((rec or {}).get("message") or {}).get("resource") or {}).get("primary") or {}).get("URL")
        if not home:
            return doi, "down", {"before": when, "status": code}
        if home.split("//")[-1].rstrip("/") != page_url(doi).split("//")[-1].rstrip("/"):
            st, code, final, body = pagewatch.http(home, max_bytes=6_000_000, timeout=45)
        if st == "missing":
            return doi, "page-missing", {"before": when, "status": code}
    if st != "ok":
        return doi, "down", {"before": when, "status": code}
    a = read_after(body)
    if a["early"]:
        return doi, "early", {"before": when}
    if a["corrected"]:
        return doi, "corrected", {"before": when}
    n, absent, edits = compare(before, a["text"])
    f = {"before": when, "source": source, "n": n, "absent": absent, "title": info["title"], "url": page_url(doi)}
    if not a["article"] or not n or absent > 0.35 * n:
        return doi, "unreadable", f
    return doi, "differs" if edits else "same", dict(f, edits=edits[:8], edits_total=len(edits))


def timing(url, edits):
    """Was the old sentence still on the page before the outage? Asks the Wayback Machine for its last copy from before then."""
    _, a, ts = wayback_copy(url)
    if not a:
        return "unknown", None
    old = deepread.norm(a["text"])
    was, now = (sum(deepread.norm(e[k]).rstrip(".") in old for e in edits) for k in ("was", "now"))
    link = f"https://web.archive.org/web/{ts}/{url}"
    return ("changed since" if was > now else "older difference" if now > was else "unknown"), link


# ---------------------------------------------------------------- the run

def build_list(c, b):
    st = kv_get(c, "sw_list") or {"cursor": "*", "n": 0}
    while st["cursor"] and st["n"] < LIST_MAX and b.left():
        d = openalex("works", filter=FILTER, select="doi,ids,cited_by_count", sort="cited_by_count:desc", cursor=st["cursor"], **{"per-page": "200"})
        if not d:
            break
        rows = []
        for w in d.get("results", []):
            m = re.search(r"(\d+)/?$", str((w.get("ids") or {}).get("pmcid") or ""))
            doi = norm_doi(w.get("doi"))
            if m and doi:
                rows.append((doi, int(m.group(1)), w.get("cited_by_count") or 0, "new"))
        c.executemany("INSERT OR IGNORE INTO sw(doi,pmc,cites,state) VALUES(?,?,?,?)", rows)
        st = {"cursor": (d.get("meta") or {}).get("next_cursor") if d.get("results") else None, "n": st["n"] + len(d.get("results") or [])}
        kv_set(c, "sw_list", st)
    st = kv_get(c, "sw_closed") or {"cursor": "*", "n": 0}
    while st["cursor"] and st["n"] < CLOSED_MAX and b.left():
        d = openalex("works", filter=CLOSED, select="doi,cited_by_count", sort="cited_by_count:desc", cursor=st["cursor"], **{"per-page": "200"})
        if not d:
            break
        c.executemany("INSERT OR IGNORE INTO sw(doi,pmc,cites,state) VALUES(?,0,?,'new')",
                      [(norm_doi(w["doi"]), w.get("cited_by_count") or 0) for w in d.get("results", []) if norm_doi(w.get("doi"))])
        st = {"cursor": (d.get("meta") or {}).get("next_cursor") if d.get("results") else None, "n": st["n"] + len(d.get("results") or [])}
        kv_set(c, "sw_closed", st)
    log(f"springer: {c.execute('SELECT COUNT(*) FROM sw').fetchone()[0]:,} papers on the list")


def record(c, doi, state, f):
    strikes, mark, first, fails, checked = c.execute("SELECT strikes, mark, first, fails, checked FROM sw WHERE doi=?", (doi,)).fetchone()
    if state == "down":                                     # says nothing about the paper: keep what we know and try again
        c.execute("UPDATE sw SET fails=fails+1, checked=? WHERE doi=?", (now_iso(), doi))
        return
    new = None
    if state in ("differs", "page-missing"):
        new = hashlib.md5(json.dumps([[deepread.norm(e["was"]), deepread.norm(e["now"])] for e in f.get("edits", [])] or [state]).encode()).hexdigest()
        if new != mark:
            strikes, first = 1, now_iso()
        elif pagewatch.days_since(first) >= AGAIN_DAYS:
            strikes += 1
    c.execute("UPDATE sw SET state=?, checked=?, before_date=?, sentences=?, absent=?, mark=?, first=?, strikes=?, fails=0, finding=? WHERE doi=?",
              (state, now_iso(), f.get("before"), f.get("n"), f.get("absent"), new, first if new else None, strikes if new else 0,
               json.dumps(f) if new else None, doi))


def check(c, b):
    again = (datetime.datetime.utcnow() - datetime.timedelta(days=AGAIN_DAYS)).isoformat()
    todo = c.execute("""SELECT doi, pmc FROM sw WHERE (strikes=1 AND first<?) OR (state='unreadable' AND checked<?) OR (state='new' AND fails<8)
                        ORDER BY strikes DESC, state='unreadable', fails, cites DESC LIMIT 60000""", (again, again)).fetchall()
    log(f"springer: {len(todo):,} papers to compare")
    n = {}
    down = 0
    with cf.ThreadPoolExecutor(WORKERS) as ex:
        for i in range(0, len(todo), 30):
            if not b.left(120):
                break
            got = list(ex.map(look, todo[i:i + 30]))
            for doi, state, f in got:
                record(c, doi, state, f)
                n[state] = n.get(state, 0) + 1
            c.commit()
            down = down + 1 if sum(s == "down" for _, s, _ in got) >= 25 else 0
            if down >= 3:
                log("springer: the sites (or the archives) are refusing or failing, so stopping for today")
                break
    log(f"springer: this run {n}")


def held(c):
    q = lambda s: c.execute(s).fetchone()[0]
    done, diff = q("SELECT COUNT(*) FROM sw WHERE state IN ('same','differs')"), q("SELECT COUNT(*) FROM sw WHERE state='differs' AND strikes>=2")
    return diff > max(HOLD_MIN, HOLD_SHARE * done)


def send(c, b):
    """Confirmed differences go to the review list, unless there are so many that it must be a pattern."""
    if held(c):
        log("springer: too many papers differ, so this is a pattern in the pages. Held, nothing sent.")
        return
    for doi, state, finding, first in c.execute("SELECT doi, state, finding, first FROM sw WHERE strikes>=2 AND sent=0").fetchall():
        if not b.left(90):
            break
        f = json.loads(finding)
        if deepread.announced(doi):
            c.execute("UPDATE sw SET sent=2 WHERE doi=?", (doi,))        # a notice is on record, or Crossref couldn't say
            continue
        if state == "page-missing":
            sev, summary, when, link = 3, "Paper's page has been missing since the outage, with no notice", "unknown", None
        else:
            sev, summary = verdict(f["edits"])
            when, link = timing(f["url"], f["edits"])
            summary += {"changed since": ", and the page still had the old text before it", "older difference": " (but the page already differed before it)",
                        "unknown": ""}[when]
            if when == "older difference":
                sev = 1
        detail = {"title": f.get("title"), "when": when, "archive_copy_dated": f["before"], "compared_with": f.get("source"), "first_seen": first, "differences_in_all": f.get("edits_total"),
                  "what_changed": [f"[{e['part']}] was: {e['was']} now: {e['now']}" for e in f.get("edits", [])]}
        pmc = c.execute("SELECT pmc FROM sw WHERE doi=?", (doi,)).fetchone()[0]
        pagewatch.log_change(c, doi, "deep", sev, summary, detail, {"doi_link": f"https://doi.org/{doi}", "before": f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{pmc}/" if pmc else link,
                             "archived_page": link}, "springer-outage")
        c.execute("UPDATE sw SET sent=1 WHERE doi=?", (doi,))
        c.commit()
    c.commit()


def write_site(c):
    q = lambda s: c.execute(s).fetchone()[0] or 0
    out = {"updated": now_iso(), "read_me": "Leads are unreviewed differences between two copies, most with ordinary causes. None is a claim about any person.",
           "listed": q("SELECT COUNT(*) FROM sw"), "states": dict(c.execute("SELECT state, COUNT(*) FROM sw GROUP BY state").fetchall()),
           "sentences_compared": q("SELECT SUM(sentences) FROM sw WHERE state IN ('same','differs')"),
           "waiting_for_a_second_look": q("SELECT COUNT(*) FROM sw WHERE strikes=1"), "confirmed_twice": q("SELECT COUNT(*) FROM sw WHERE strikes>=2"),
           "held_as_a_pattern": held(c), "failed_visits": q("SELECT COUNT(*) FROM sw WHERE fails>0"),
           "leads": dict(c.execute("SELECT summary, COUNT(*) FROM changes GROUP BY summary").fetchall()),
           "review": dict(c.execute("SELECT status, COUNT(*) FROM changes WHERE severity>=2 GROUP BY status").fetchall())}
    os.makedirs(SITE, exist_ok=True)
    with open(os.path.join(SITE, "springer.json"), "w") as f:
        json.dump(out, f, indent=1)
    log("springer: " + json.dumps(out))


def run(minutes):
    c = db()
    c.executescript(SCHEMA)
    build_list(c, Budget(minutes * 0.1))
    check(c, Budget(minutes * 0.8))
    send(c, Budget(minutes * 0.08))
    Budget(15)
    try:
        import autoreview
        autoreview.run(c, "springer")
    except Exception as e:
        log(f"springer: review step failed: {e}")
    c.commit()
    write_site(c)


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 60)
