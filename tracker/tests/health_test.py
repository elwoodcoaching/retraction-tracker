"""The health check must stay quiet when all is well and speak up for each kind of trouble."""
import datetime as dt, json, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import health
now = dt.datetime(2026, 12, 30, 12, tzinfo=dt.timezone.utc)
good = {"summary.json": {"updated": "2026-12-30T03:00:00Z", "scope": {"papers": 6000000}, "all_fields": {"tagged": 60000, "counts": {"All": {"retractions": {"month": 650}}}}},
        "wide.json": {"updated": "2026-12-30T03:00:00Z", "doi_records": 160000, "pages": {"ok": 60000, "blocked": 80000}}}
def run(**chg):
    d = tempfile.mkdtemp()
    for n, v in good.items():
        v = json.loads(json.dumps(v))
        for path, val in chg.items():
            f, *ks = path.split("__")
            if f + ".json" == n:
                x = v
                for k in ks[:-1]: x = x[k]
                x[ks[-1]] = val
        json.dump(v, open(os.path.join(d, n), "w"))
    return health.files(d, lambda n: good.get(n), now)
assert run() == [], run()
assert any("nothing new" in x for x in run(summary__updated="2026-12-27T03:00:00Z"))
assert any("fell from" in x for x in run(summary__scope__papers=12))
assert any("could be read" in x for x in run(wide__pages__ok=100))
assert any("Check before posting" in x for x in run(summary__all_fields__counts__All__retractions__month=3))
L = lambda step, msg: f"track\t{step}\t2026-12-30T08:00:00.0000000Z {msg}"
quiet = "\n".join([L("Notices", "08:00 notices: 12 rows"), L("Notices", "retry 0 HTTP Error 429: Too Many Requests"), L("Pages", "urllib.error.HTTPError: 503")])
assert health.log_problems(quiet, "Main") == [], health.log_problems(quiet, "Main")
loud = health.log_problems("\n".join([L("Full-text changes", "Traceback (most recent call last):"), L("Full-text changes", "KeyError: 'doi'"), L("Full-text changes", "##[error]Process completed with exit code 1.")]), "Main")
assert loud == ["Main: “Full-text changes” failed. KeyError: 'doi'"], loud
print("health check: all cases passed")
