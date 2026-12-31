"""Quiet removals: what gets listed, what comes off, and that a broken source changes nothing."""
import datetime as dt, os, sys, tempfile
os.environ["TRACKER_STATE"] = tempfile.mkdtemp(); os.environ["TRACKER_SITE_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import common, notices, quiet as Q
import master
master.EXTRA = ""

def w(doi, title, **k):
    return dict({"DOI": doi, "title": [title], "type": "journal-article", "publisher": "P", "container-title": ["J"], "volume": "1", "issued": {"date-parts": [[2020]]}}, **k)
own = lambda d: [{"DOI": d, "type": "retraction", "updated": {"date-time": "2026-01-01T00:00:00Z"}}]
note = [{"DOI": "10.1/notice", "type": "retraction", "updated": {"date-time": "2026-01-01T00:00:00Z"}}]
T = "Long enough title about sleep and memory in older adults"

# who belongs in the table
assert Q.judge(w("10.1/a", "RETRACTED: " + T, **{"updated-by": own("10.1/a")}), []) == "own"
assert Q.judge(w("10.1/b", "WITHDRAWN: " + T), []) == "pulled"
assert Q.judge(w("10.1/c", T), ["PubMed"]) == "silent"
assert Q.judge(w("10.1/d", "RETRACTED: " + T, **{"updated-by": note}), []) is None          # a notice is linked
assert Q.judge(w("10.1/e", "RETRACTED: " + T), ["PubMed"]) is None                          # marked, and listed elsewhere
assert Q.judge(w("10.1/f", T), []) is None                                                  # an ordinary paper
assert Q.judge(w("10.1002/14651858.CD1", "WITHDRAWN: " + T), []) is None                    # Cochrane housekeeping
assert Q.judge(w("10.1/g", "Withdrawal of antiepileptic drugs in seizure-free adults"), []) is None
assert Q.judge(w("10.1/h", "Retracted literature in medicine: a survey of the last ten years"), []) is None

# a notice's own title beats how it was filed
assert notices.said(["Retraction notice to \u201c" + T + "\u201d"]) == "Retraction"
assert notices.said(["Notice of Retraction: " + T]) == "Retraction"
assert notices.said(["Erratum to " + T]) is None and notices.said(["Withdrawal of antiepileptic drugs"]) is None and notices.said([]) is None

# the life of an entry
c = common.db(); c.executescript(Q.SCHEMA); common.kv_set(c, "quiet_seed", 1)
old = (dt.date.today() - dt.timedelta(days=90)).isoformat(); new = (dt.date.today() - dt.timedelta(days=5)).isoformat()
Q.add(c, "10.1/a", "own", w("10.1/a", "RETRACTED: " + T), "Crossref", old)
Q.add(c, "10.1/z", "own", w("10.1/z", "RETRACTED: " + T), "Crossref", new)
d = Q.publish(c)
assert (d["classes"]["own"]["n"], d["waiting"]) == (1, 1), d                                 # 60 days first
c.execute("UPDATE quiet SET checked='2026-01-01'")
Q.by_doi = lambda dois: None                                                                # Crossref is down
assert Q.suspects(c, common.Budget(1))["cleared"] == 0 and Q.publish(c)["classes"]["own"]["n"] == 1
Q.by_doi = lambda dois: {}                                                                  # Crossref answers with nothing
Q.suspects(c, common.Budget(1)); assert Q.publish(c)["classes"]["own"]["n"] == 1
c.execute("UPDATE quiet SET checked='2026-01-01'")
Q.by_doi = lambda dois: {"10.1/a": w("10.1/a", "RETRACTED: " + T, **{"updated-by": note}), "10.1/z": w("10.1/z", "RETRACTED: " + T, **{"updated-by": own("10.1/z")})}
assert Q.suspects(c, common.Budget(1))["cleared"] == 1                                      # a notice was posted, so it comes off
assert Q.publish(c) is None and c.execute("SELECT state FROM quiet WHERE doi='10.1/a'").fetchone()[0] == "noticed"
Q.add(c, "10.1/s", "silent", w("10.1/s", T), "PubMed", old); c.execute("UPDATE quiet SET checked='2026-01-01'")
Q.by_doi = lambda dois: {"10.1/s": w("10.1/s", T)}
Q.suspects(c, common.Budget(1)); assert Q.publish(c)["classes"]["silent"]["n"] == 1          # PubMed's list isn't loaded: keep the entry
# PubMed's list: pages, a day that runs out of time, a short download, and dates taken from each paper's own notice
N = 2400
def epmc(limit=None, core=None):
    calls = [0]
    def get(u, p, **k):
        calls[0] += 1
        if limit and calls[0] > limit: return None
        if p["resultType"] == "lite":
            at = 0 if p["cursorMark"] == "*" else int(p["cursorMark"])
            it = [{"pmid": str(i), "doi": f"10.9/{i}", "title": "Retraction Note to: x" if i % 100 == 0 else T, "pubType": "journal article"} for i in range(at, min(at + 1000, N))]
            return {"hitCount": N, "resultList": {"result": it}, "nextCursorMark": str(at + len(it)) if it else p["cursorMark"]}
        ids = [x.split(":")[1] for x in p["query"].replace("(", " ").replace(")", " ").split() if x.startswith("EXT_ID")]
        return {"resultList": {"result": [{"pmid": i, "firstPublicationDate": "2025-05-05", "commentCorrectionList": {"commentCorrection": [{"type": "Retraction in", "id": "9" + i}]}} for i in ids]}}
    return get
Q.get = epmc(limit=2); Q.pubmed(c, common.Budget(1)); assert c.execute("SELECT COUNT(*) FROM pmr").fetchone()[0] == 0 and not common.kv_get(c, "pm_day")
Q.get = epmc(); Q.pubmed(c, common.Budget(1))
assert c.execute("SELECT COUNT(*), SUM(skip), MIN(since), MAX(since) FROM pmr").fetchone() == (N, 24, "2025-05-05", "2025-05-05"), c.execute("SELECT COUNT(*), SUM(skip), MIN(since), MAX(since) FROM pmr").fetchone()
common.kv_set(c, "pm_day", "2026-01-01"); N = 900; Q.pubmed(c, common.Budget(1)); assert c.execute("SELECT COUNT(*) FROM pmr").fetchone()[0] == 2400     # suddenly short: ignored
print("quiet removals: all cases passed")
