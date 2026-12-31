"""Outage drill: run every checker against a fake internet, healthy first and then broken in many ways.

A broken internet says nothing about any paper, so after every kind of breakage the tracker must have accused no one
and must still hold everything it knew before. Usage: python tests/drill.py            (all scripts, all breakages)
                                                      python tests/drill.py pagewatch  (one script)
"""
import io, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
SCRIPTS = {s: [10] for s in ("notices", "scope", "textwatch", "history", "funding", "prominence", "people", "noticetext", "vanish", "pagewatch",
                             "downstream", "widewatch", "deepread", "globalwatch", "springerwatch", "harvardwatch", "quiet")}
SCRIPTS["metawatch"] = [10, 10]
# A site that answers "not found" for everything is broken too. Only the scripts that look at paper pages can be fooled by it.
CAUGHT = {"vanish": ["gone"], "pagewatch": ["gone"], "metawatch": ["edited"], "globalwatch": ["edited"]}
BREAKS = ["all-404", "503", "500", "429", "403", "timeout", "robot", "maintenance", "blank", "empty-json", "half"]
N = 40
DOIS = [f"10.1016/j.drill.2020.{i:03d}" for i in range(N // 2)] + [f"10.1186/s{i:05d}-020-1" for i in range(N // 2)]
PARA = ("We measured the outcome in {n} adults and found a difference of {p}% between the two groups after twelve weeks of follow up, "
        "and the estimate stayed the same when we adjusted for age, income and region in every model that we fitted. ")


def article(doi):
    i = DOIS.index(doi) if doi in DOIS else 1
    secs = "".join(f'<section data-title="{t}"><h2>{t}</h2>' + "".join(f"<p>{PARA.format(n=100 + i + k, p=10 + k)}Part {k} of {t}.</p>" for k in range(6)) + "</section>"
                   for t in ("Abstract", "Methods", "Results", "Discussion"))
    return (f'<html><head><title>Drill paper {i}</title><meta name="citation_title" content="Drill paper {i} on outcomes">'
            f'<meta name="citation_doi" content="{doi}"><meta name="citation_author" content="Ada Smith">'
            f'<meta name="citation_pdf_url" content="https://pub.example/pdf/{doi}"></head><body>{secs}</body></html>').encode()


def cr(doi):
    return {"DOI": doi, "title": [f"Drill paper {DOIS.index(doi)} on outcomes"], "author": [{"given": "Ada", "family": "Smith"}, {"given": "Bo", "family": "Jones"}],
            "abstract": "<p>" + PARA.format(n=100, p=12) + "</p>", "reference-count": 30, "references-count": 30, "type": "journal-article", "container-title": ["Drill Journal"],
            "publisher": "Drill", "member": "78", "ISSN": ["1234-5678"], "deposited": {"date-time": "2026-12-01T00:00:00Z", "timestamp": 1},
            "indexed": {"date-time": "2026-12-01T00:00:00Z"}, "created": {"date-time": "2020-01-01T00:00:00Z", "date-parts": [[2020, 1, 1]]},
            "issued": {"date-parts": [[2020, 1, 1]]}, "published": {"date-parts": [[2020, 1, 1]]}, "resource": {"primary": {"URL": f"https://pub.example/{doi}"}}}


def oa(doi):
    i = DOIS.index(doi)
    return {"id": f"https://openalex.org/W{i + 1}", "doi": f"https://doi.org/{doi}", "title": f"Drill paper {i} on outcomes", "cited_by_count": 5000 - i,
            "publication_year": 2020, "publication_date": "2020-01-01", "type": "article", "is_retracted": False,
            "ids": {"doi": f"https://doi.org/{doi}", "pmcid": f"https://www.ncbi.nlm.nih.gov/pmc/articles/{7000000 + i}"},
            "primary_topic": {"field": {"id": "https://openalex.org/fields/33", "display_name": "Social Sciences"}, "domain": {"display_name": "Social Sciences"}},
            "primary_location": {"landing_page_url": f"https://pub.example/{doi}", "source": {"id": "https://openalex.org/S1", "display_name": "Drill Journal", "issn_l": "1234-5678", "issn": ["1234-5678"], "host_organization_name": "Drill"}},
            "best_oa_location": {"pdf_url": f"https://pub.example/pdf/{doi}", "landing_page_url": f"https://pub.example/{doi}"}, "open_access": {"is_oa": True, "oa_url": f"https://pub.example/{doi}"},
            "authorships": [{"author": {"id": "https://openalex.org/A1", "display_name": "Ada Smith"}, "institutions": []}], "biblio": {}, "funders": [], "awards": [], "abstract_inverted_index": {"We": [0], "measured": [1]}}


def healthy(url):
    u = urllib.parse.unquote(url)
    named = [d for d in DOIS if d in u.lower()]
    if "/api/handles/" in u:
        d = u.split("/api/handles/")[1].split("?")[0]
        return json.dumps({"responseCode": 1, "handle": d, "values": [{"index": 1, "type": "URL", "data": {"format": "string", "value": f"https://pub.example/{d}"}}]}).encode()
    if "api.crossref.org" in u:
        m = re.search(r"/works/(10\.[^?]+)", u)
        if m:
            return json.dumps({"status": "ok", "message": cr(m[1])}).encode() if m[1] in DOIS else None
        items = [cr(d) for d in named] or ([cr(d) for d in DOIS] if "deposit-date" in u else [])
        return json.dumps({"status": "ok", "message": {"total-results": len(items), "items": items if "offset=0" in u or "offset" not in u else [], "next-cursor": None}}).encode()
    if "api.openalex.org" in u:
        res = [oa(d) for d in named] or ([oa(d) for d in DOIS] if "/works" in u and "cursor=*" in u else [])
        return json.dumps({"meta": {"count": len(res), "next_cursor": None, "per_page": 200}, "results": res, "group_by": []}).encode()
    if "retractionwatch" in u:
        rows = "".join(f'{i},Drill paper {i},,,Drill Journal,Drill,US,Ada Smith,,,12/1/2024 0:00,10.1/r{i},,1/1/2020 0:00,{d},,Retraction,Paper Mill;,,\n' for i, d in enumerate(DOIS[:6]))
        return ("Record ID,Title,Subject,Institution,Journal,Publisher,Country,Author,URLS,ArticleType,RetractionDate,RetractionDOI,RetractionPubMedID,"
                "OriginalPaperDate,OriginalPaperDOI,OriginalPaperPubMedID,RetractionNature,Reason,Paywalled,Notes\n" + rows).encode()
    if "web.archive.org" in u:
        return b"[]" if "json" in u else b""
    if "pub.example" in u or "doi.org/" in u or "springer" in u or "nature.com" in u or "biomedcentral" in u:
        return article(named[0]) if named else None
    return b"{}"


def edited(body):
    """Quietly change one paper's title, abstract and results, in whichever form it is being served."""
    n, d = 27, DOIS[27]
    b = body.decode()
    if b.startswith("{"):
        j = json.loads(b)
        def walk(x):
            if isinstance(x, dict):
                if x.get("DOI") == d:
                    x["title"] = ["A wholly different claim about something else"]; x["abstract"] = "<p>" + PARA.format(n=999, p=48).replace("adults", "children") + "</p>"
                    x["deposited"] = {"date-time": "2026-12-28T00:00:00Z", "timestamp": 2}; x["author"] = x["author"][:1]
                for v in x.values(): walk(v)
            elif isinstance(x, list):
                for v in x: walk(v)
        walk(j)
        return json.dumps(j).encode()
    return re.sub(r"difference of 1(\d)%", r"difference of 4\1%", b).encode() if f'content="{d}"' in b else body


class Reply(io.BytesIO):
    def __init__(self, body, url, status=200):
        super().__init__(body); self.url, self.status, self.code, self.headers = url, status, status, {"Content-Type": "text/html"}
    def geturl(self): return self.url
    def getcode(self): return self.status
    def info(self): return self.headers


CHAL = b"<html><head><title>Client Challenge</title></head><body>Checking your browser</body></html>"
MAINT = b"<html><head><title>Scheduled maintenance</title></head><body><h1>We'll be back soon</h1><p>This service is not available at the moment. We are working to restore it.</p></body></html>"


def install(mode):
    from email.message import Message
    def opener(req, *a, **k):
        url = req if isinstance(req, str) else req.full_url
        if mode in ("503", "500", "429", "403"):
            raise urllib.error.HTTPError(url, int(mode), "broken", Message(), io.BytesIO(b"<html><title>Error</title>page not found</html>"))
        if mode == "timeout":
            raise urllib.error.URLError("timed out")
        if mode in ("robot", "maintenance", "blank"):
            return Reply({"robot": CHAL, "maintenance": MAINT, "blank": b""}[mode], url)
        if mode == "empty-json" and ("api." in url or "/api/" in url):
            return Reply(b"{}", url)
        page = "api." not in url and "/api/" not in url and "web.archive.org" not in url
        if page and (mode == "all-404" or mode == "gone" and DOIS[27] in urllib.parse.unquote(url)):
            raise urllib.error.HTTPError(url, 404, "not found", Message(), io.BytesIO(b"<html><title>Page not found</title></html>"))
        if mode == "gone" and "/api/handles/" in url and DOIS[27] in urllib.parse.unquote(url):
            raise urllib.error.HTTPError(url, 404, "not found", Message(), io.BytesIO(b'{"responseCode":100}'))
        body = healthy(url)
        if mode == "edited" and body and DOIS[27] in urllib.parse.unquote(url) + body.decode():
            body = edited(body)
        if body is None:
            raise urllib.error.HTTPError(url, 404, "not found", Message(), io.BytesIO(b""))
        if mode == "half" and len(body) > 400:
            body = body[:len(body) // 2]
        return Reply(body, url)
    urllib.request.urlopen = opener
    # A pretend clock: a pause moves it forward instead of waiting, so polite spacing and time limits still behave normally.
    import threading
    real, skipped, lock = time.time, [0.0], threading.Lock()
    def pause(s):
        with lock:
            skipped[0] += max(0.0, s or 0) / 8
    time.sleep = pause
    time.time = lambda: real() + skipped[0]


def child(script, mode):
    install(mode)
    import importlib
    m = importlib.import_module(script)
    if script == "quiet":
        import common
        c = common.db()
        m.run(c, common.Budget(10)); c.commit(); c.close()
        return
    m.run(*SCRIPTS[script])


def seed():
    import common
    c = common.db()
    c.execute("CREATE TABLE IF NOT EXISTS main.priority(doi TEXT PRIMARY KEY, score REAL, why TEXT) WITHOUT ROWID")
    for i, d in enumerate(DOIS):
        c.execute("INSERT OR REPLACE INTO scope VALUES(?,?,?,?,?,?)", (d, 33, 2020, 5000 - i, 1, f"https://pub.example/pdf/{d}"))
    c.execute("INSERT INTO notices VALUES('10.1/n1',?,'Correction','2024-01-01','J')", (DOIS[3],))
    c.execute("INSERT INTO rw VALUES(?,'Retraction','2024-01-01','Paper Mill','','J')", (DOIS[4],))
    c.commit(); c.close()


def age(state):
    """Make every paper due again: as if five weeks had passed."""
    for f in os.listdir(state):
        if not f.endswith(".sqlite"):
            continue
        c = sqlite3.connect(os.path.join(state, f))
        for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            for col in [r[1] for r in c.execute(f'PRAGMA table_info("{t}")')]:
                if col in ("checked", "first_strike", "seen", "last", "last_seen", "due", "read_at"):
                    try:
                        c.execute(f'UPDATE "{t}" SET "{col}"=strftime(\'%Y-%m-%dT%H:%M:%SZ\', "{col}", \'-35 days\') WHERE "{col}" LIKE \'20__-__-__T%\'')
                    except sqlite3.Error:
                        pass
        # daily walks have reached "today" by now; put them back a day so that each visit has a day to walk
        yday = json.dumps(time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400)))
        try:
            c.execute("UPDATE kv SET v=? WHERE k='rw_refreshed'", (json.dumps("2026-01-01"),))      # its weekly refresh is due
        except sqlite3.Error:
            pass
        for k in ("redeposit_day", "live_day"):
            try:
                c.execute("UPDATE kv SET v=? WHERE k=?", (yday, k))
            except sqlite3.Error:
                pass
        c.commit(); c.close()


LEADS = ("changes", "cand", "cands", "candidates", "flags", "leads")


def look(state):
    leads, rows = {}, {}
    for f in sorted(os.listdir(state)):
        if f.endswith(".sqlite"):
            c = sqlite3.connect(os.path.join(state, f))
            for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
                n = c.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                rows[f"{f}:{t}"] = n
                if t in LEADS and n:
                    leads[t] = [str(r)[:260] for r in c.execute(f'SELECT * FROM "{t}" LIMIT 60')]
            c.close()
    return leads, rows


os.environ["TZ"] = "UTC"      # as on GitHub, so "yesterday" means the same day everywhere
time.tzset()


def main(only):
    bad = 0
    top = tempfile.mkdtemp(prefix="drill-")
    def call(script, mode, state):
        env = dict(os.environ, TRACKER_STATE=state, SHADOW_STATE=state, TRACKER_SITE_DATA=os.path.join(state, "site"), TRACKER_REVIEW="", TRACKER_REVIEW_TOKEN="", SW_LIST="40", SW_CLOSED="0")
        os.makedirs(os.path.join(state, "site"), exist_ok=True)
        return subprocess.run([sys.executable, os.path.abspath(__file__), "--child", script, mode], env=env, capture_output=True, text=True, timeout=300)
    for s in only or SCRIPTS:
        base = os.path.join(top, s); os.makedirs(base)
        subprocess.run([sys.executable, os.path.abspath(__file__), "--seed"], env=dict(os.environ, TRACKER_STATE=base), check=True)
        problems = []
        for _ in range(2):
            r = call(s, "ok", base); age(base)
            if r.returncode:
                problems.append("healthy: crashed: " + r.stderr.strip().splitlines()[-1][:200]); break
        l0, r0 = look(base)
        if l0:
            problems.append(f"healthy: accused someone when nothing changed: {l0}")
        for mode in BREAKS:
            st = os.path.join(top, s + "-" + mode); shutil.copytree(base, st)
            for _ in range(5):
                try:
                    r = call(s, mode, st)
                except subprocess.TimeoutExpired:
                    problems.append(f"{mode}: never finished"); break
                if r.returncode:
                    problems.append(f"{mode}: crashed: " + r.stderr.strip().splitlines()[-1][:200]); break
                age(st)
            l1, r1 = look(st)
            if {k: len(v) for k, v in l1.items()} != {k: len(v) for k, v in l0.items()}:
                problems.append(f"{mode}: ACCUSED SOMEONE: {l1}")
            lost = {k: (n, r1.get(k)) for k, n in r0.items() if r1.get(k, 0) < n}
            if lost:
                problems.append(f"{mode}: lost records: {lost}")
            # and once the internet is back, everything must read as unchanged
            for _ in range(2):
                call(s, "ok", st); age(st)
            l2, _ = look(st)
            if {k: len(v) for k, v in l2.items()} != {k: len(v) for k, v in l1.items()}:
                problems.append(f"{mode}, then recovery: ACCUSED SOMEONE: {l2}")
            shutil.rmtree(st)
        for mode in CAUGHT.get(s, []):              # and a real change must still be caught, or the drill proves nothing
            st = os.path.join(top, s + "-" + mode); shutil.copytree(base, st)
            for _ in range(5):
                call(s, mode, st); age(st)
            l1, _ = look(st)
            if not any(DOIS[27] in r for v in l1.values() for r in v):
                problems.append(f"{mode}: MISSED a planted change")
            shutil.rmtree(st)
        print(("FAIL " if problems else "ok   ") + s + f"  ({sum(1 for n in r0.values() if n)} tables filled)", flush=True)
        for p in problems:
            print("     -", p[:700], flush=True)
        bad += bool(problems)
    shutil.rmtree(top)
    print("outage drill:", "ALL CLEAR" if not bad else f"{bad} script(s) failed")
    return bad


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["--child"]:
        child(a[1], a[2])
    elif a[:1] == ["--seed"]:
        seed()
    else:
        sys.exit(1 if main(a) else 0)
