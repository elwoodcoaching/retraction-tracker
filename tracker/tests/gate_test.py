"""What reaches the site: bad records are cleaned on arrival, junk is never listed, and a list that fails its checks is never published."""
import datetime as dt, io, json, os, sys, tempfile
os.environ["TRACKER_STATE"] = tempfile.mkdtemp(); os.environ["TRACKER_SITE_DATA"] = SITE = tempfile.mkdtemp()
for k in ("TRACKER_REVIEW_REPO", "GITHUB_TOKEN"): os.environ.pop(k, None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import common, notices, quiet, master, allfields, health, publish
master.EXTRA = ""
T = "Sleep and memory in older adults: a trial"

# --- on arrival
real = common.get
common.get = lambda *a, **k: {"message": {"total-results": 4, "items": [None, {"DOI": 7}, {"DOI": "10.1000/ok", "title": "one string", "created": {"date-parts": [[None]]},
    "update-to": ["x", {"DOI": "10.1000/p", "type": "retraction", "updated": None}, {"DOI": "", "type": "retraction"}], "updated-by": 5}, {"title": ["no doi"]}]}}
got = common.crossref("works")["message"]["items"]
assert [w["DOI"] for w in got] == ["10.1000/ok"] and got[0]["title"] == ["one string"] and got[0]["created"] == {} and len(got[0]["update-to"]) == 1 and got[0]["updated-by"] == []
common.get = real

# --- into the database
c = common.db(); c.executescript(quiet.SCHEMA); common.kv_set(c, "notices_since", "2026-12-30")
D = lambda s: {"date-time": s + "T00:00:00Z", "date-parts": [[int(x) for x in s.split("-")]]}
up = lambda doi, kind="retraction", src="publisher": {"DOI": doi, "type": kind, "source": src, "updated": D("2026-12-01")}
rec = lambda doi, title, to, **k: dict({"DOI": doi, "title": [title], "container-title": ["J"], "created": D("2020-01-01"), "deposited": D("2026-12-20"), "update-to": to}, **k)
notices._store(c, [
    rec("10.1000/a", "RETRACTED: " + T, [up("10.1000/a")], assertion=[{"value": "This article was retracted on 2 December 2024."}]),
    rec("10.1000/n1", "Retraction notice", [up("10.1000/copied", src="retraction-watch")]),         # Crossref's copy of Retraction Watch: not a publisher's word
    rec("10.1000/n2", "Retraction notice", [up("10.5555/test1")]),                                    # Crossref's own test record
    rec("10.1000/z.retraction", "Re: " + T, [up("10.1000/z.retraction")]),                            # a notice filed as its own paper
    rec("10.1000/boxes", T, [up("10.1000/boxes", k) for k in ("retraction", "withdrawal", "correction", "erratum", "removal")])])
have = {r[0]: r[1] for r in c.execute("SELECT target_doi, date FROM notices")}
assert have == {"10.1000/a": "2024-12-02"}, have
assert master.junk("10.5555/x") and master.junk("10.1000/a.retraction") and not master.junk("10.1000/a")
assert quiet.judge(rec("10.1000/boxes", T, [], **{"updated-by": [up("10.1000/boxes", k) for k in ("retraction", "withdrawal", "correction", "erratum")]}), []) is None

# --- a cut-off Retraction Watch file never replaces a good one, even cut mid-row
HEAD = ("Record ID,Title,Subject,Institution,Journal,Publisher,Country,Author,URLS,ArticleType,RetractionDate,RetractionDOI,RetractionPubMedID,"
        "OriginalPaperDate,OriginalPaperDOI,OriginalPaperPubMedID,RetractionNature,Reason,Paywalled,Notes\n")
row = lambda i: f"{i},Paper {i},,,J,P,US,A,,,12/1/2024 0:00,10.1000/r{i},,1/1/2020 0:00,10.1000/q{i},{i},Retraction,Paper Mill;,,\n"
full = HEAD + "".join(row(i) for i in range(200))
for body, want in ((full, 200), (full[:len(full) // 2], 200), ("<html>down</html>", 200), (full + row(200), 201)):
    notices.get = lambda *a, **k: body.encode()
    notices.pull_retraction_watch(c, force=True)
    assert c.execute("SELECT COUNT(*) FROM rw").fetchone()[0] == want, (body[-60:], c.execute("SELECT COUNT(*) FROM rw").fetchone())

# --- the names on the page
W = {d: {"cited_by_count": n} for d, n in (("one-source", 9000), ("replaced", 8000), ("undated", 7000), ("sure", 50), ("sure2", 60))}
R = {"one-source": dict(two=False, date="2024-01-01", reasons=""), "replaced": dict(two=True, date="2024-01-01", reasons="Retract and Replace"),
     "undated": dict(two=True, date=None, reasons=""), "sure": dict(two=True, date="2024-01-01", reasons=""), "sure2": dict(two=True, date="2024-01-01", reasons="")}
assert allfields.most_cited(R, W) == ["sure2", "sure"]

# --- the paper-mill percentage counts only notices that say so, and a warning is settled once the paper is on the master list
import types
Y = str(dt.date.today().year - 1)
R_ = lambda i, why, nature="Retraction": dict(doi=f"10.1000/k{i}", nature=nature, date=f"{Y}-03-0{i}", orig=None, reasons=why, publisher="P", title=T, journal="J", rid=str(i))
rows = [R_(1, "Paper Mill;"), R_(2, "Concerns/Issues about Peer Review;"), R_(3, "Unreliable Data;"), R_(4, "", "Expression of concern"), R_(5, "", "Expression of concern")]
full_ = [dict(key=f"10.1000/k{i}", doi=f"10.1000/k{i}", date=f"{Y}-05-01", title=T, journal="J", replaced=0, sources="CR+RW") for i in (1, 2, 3, 5)]
keep = {n: getattr(allfields, n) for n in ("openalex", "every", "federal", "notice_years", "in_pages")}
W2 = [{"id": f"https://openalex.org/W{i}", "doi": f"https://doi.org/10.1000/k{i}", "title": T, "publication_year": 2020, "cited_by_count": 3, "primary_location": None, "authorships": [], "funders": []} for i in (1, 2, 3, 5)]
allfields.openalex = lambda *a, **k: {"results": W2, "meta": {"count": 1}}
allfields.in_pages = lambda *a, **k: []; allfields.federal = lambda *a: {}; allfields.notice_years = lambda *a: []
out_ = allfields.compute(rows, common.Budget(9), full_)
assert (out_["named_mill"]["n"], out_["named_mill"]["of"]) == (1, 3), out_["named_mill"]
assert out_["concerns"] == {"total": 2, "open": 1}, out_["concerns"]
for n, v in keep.items(): setattr(allfields, n, v)

# --- out to the site
day = (dt.date.today() - dt.timedelta(days=5)).isoformat()
c.execute("DELETE FROM notices"); c.execute("DELETE FROM rw")
for i in range(3): c.execute("INSERT INTO rw(target_doi,nature,date,title) VALUES(?,'Retraction',?,?)", (f"10.1000/m{i}", day, T))
c.execute("INSERT INTO notices VALUES('10.1000/n9','10.1000/m0','Retraction',?,'J')", (day,)); c.execute("INSERT INTO nfield VALUES('10.1000/m0','F','Health Sciences',2020,1,?,'J')", (T,))
master.build(c); c.commit(); c.close()
OLD = {"counts": {"All": {"retractions": {"year": 99}}}, "monthly": {"months": ["2019-05"], "fields": {"All": [[7, 8, 9]]}}}
def go():
    json.dump({"updated": "x", "scope": {"papers": 0}, "all_fields": OLD}, open(os.path.join(SITE, "summary.json"), "w"))
    publish.run()
    return json.load(open(os.path.join(SITE, "summary.json")))
allfields.run = lambda *a, **k: None
for m in (publish, allfields, common): m.openalex = lambda *a, **k: None
common.get = lambda *a, **k: None
s = go(); assert s["gate"] and s["all_fields"] == OLD, s["gate"]                               # three papers can't be the whole list: nothing new goes out
master.problems = lambda *a, **k: []
s = go(); assert not s["gate"] and s["all_fields"]["counts"]["All"]["retractions"]["year"] == 3, s["all_fields"]["counts"]["All"]    # every source counts, not Crossref alone
m = s["all_fields"]["monthly"]; assert m["months"][0] == "2019-05" and m["fields"]["All"][0] == [7, 8, 9] and len(m["months"]) == 13            # history is kept
json.dump({"updated": "2026-12-30T03:00:00Z", "gate": ["the list went wrong"]}, open(os.path.join(SITE, "summary.json"), "w"))
assert any("held back" in x for x in health.files(SITE, lambda n: {}, dt.datetime(2026, 12, 30, 12, tzinfo=dt.timezone.utc)))
print("gate: all cases passed")
