"""Daily health check: turns red, and so emails the repo's owner, when any tracker has quietly stopped working.

Most tracker steps are allowed to fail without stopping the run, so that one broken source can't cost a day of saved work.
That also made failures invisible. This reads each run's log and each published file, and says in plain words what is wrong.
"""
import datetime as dt
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(os.path.dirname(HERE), "data", "integrity")
REPO = os.environ.get("GITHUB_REPOSITORY", "elwoodcoaching/retraction-tracker")
# published file, hours before it counts as stale, workflow file, name
WATCH = [("summary.json", 44, "integrity-tracker.yml", "Main tracker"), ("shadow.json", 44, "shadow-watch.yml", "Shadow watch"),
         ("wide.json", 44, "wide-watch.yml", "Wide watch"), ("harvard.json", 30, "harvard-watch.yml", "Harvard watch"),
         ("springer.json", 36, "springer-watch.yml", "Springer watch"), ("all-fields.json", 24 * 10, None, "All-fields figures"),
         ("quiet.json", 44, None, "Pulled quietly table")]
# numbers that only grow: a big drop means a database was lost or a source came back empty
GROWS = {"summary.json": ["scope.papers", "watch.metadata_baselined", "all_fields.tagged", "all_fields.sources.total", "all_fields.sources.pubmed"], "shadow.json": ["records_watched"],
         "wide.json": ["doi_records", "text.fingerprinted"], "all-fields.json": ["retracted", "cited_after"],
         "quiet.json": ["classes.own.n", "classes.pulled.n", "classes.silent.n"]}


def dig(d, path):
    for k in path.split("."):
        d = d.get(k) if isinstance(d, dict) else None
    return d


def hours_old(stamp, now):
    try:
        t = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return (now - (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc))).total_seconds() / 3600
    except Exception:
        return None


def files(data, before, now):
    """Problems in the published files. before(name) gives the version from about a week ago, or None."""
    bad = []
    for name, limit, _, label in WATCH:
        p = os.path.join(data, name)
        if not os.path.exists(p):
            continue                                   # not switched on yet
        try:
            d = json.load(open(p))
        except ValueError:
            bad.append(f"{label}: the published file {name} is damaged.")
            continue
        age = hours_old(d.get("updated") or "", now)
        if age is None:
            bad.append(f"{label}: {name} has no readable date.")
        elif age > limit:
            bad.append(f"{label}: nothing new for {age / 24:.1f} days.")
        old = before(name) or {}
        for k in GROWS.get(name, []):
            a, b = dig(old, k), dig(d, k)
            if a and (not b or b < 0.9 * a):
                bad.append(f"{label}: {k} fell from {a:,} to {b or 0:,}.")
        if name == "wide.json":
            pg = d.get("pages") or {}
            tot = sum(v for v in pg.values() if isinstance(v, int))
            if tot > 1000 and pg.get("ok", 0) < 0.25 * tot:
                bad.append(f"{label}: only {100 * pg.get('ok', 0) // tot}% of paper pages could be read.")
        if name == "summary.json" and d.get("gate"):
            bad.append(f"{label}: new retraction figures were held back. " + "; ".join(d["gate"])[:400])
        if name == "summary.json":
            c, o = dig(d, "all_fields.counts.All.retractions.month"), dig(old, "all_fields.counts.All.retractions.month")
            if o and o > 100 and c is not None and (c < 0.2 * o or c > 8 * o):
                bad.append(f"{label}: retractions in the past month went from {o:,} to {c:,}. Check before posting.")
    return bad


STEP = re.compile(r"^(?P<job>[^\t]*)\t(?P<step>[^\t]*)\t(?:\ufeff)?\S*\s*(?P<msg>.*)$")
SAID = re.compile(r"Traceback \(most recent call last\)|\b\w*(Error|Exception): |stopped: \w+: |section \w+ failed|##\[error\]", re.I)
MUTE = re.compile(r"HTTPError|URLError|Error 429|Error 503|continue-on-error", re.I)


def log_problems(text, label):
    """Steps that failed or crashed inside a run that still showed green."""
    hit = {}
    for line in text.splitlines():
        m = STEP.match(line)
        step, msg = (m["step"], m["msg"]) if m else ("a step", line)
        if SAID.search(msg) and not MUTE.search(msg):
            hit.setdefault(step.strip() or "a step", []).append(re.sub(r"##\[error\]", "", msg).strip()[:200])
    out = []
    for step, msgs in hit.items():
        best = next((x for x in reversed(msgs) if not x.startswith(("Traceback", "Process completed"))), msgs[-1])
        out.append(f"{label}: “{step}” failed. {best}")
    return out


def gh(*a):
    r = subprocess.run(["gh", *a], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def runs(now):
    bad = []
    for _, limit, wf, label in WATCH:
        if not wf or not os.path.exists(os.path.join(os.path.dirname(HERE), ".github", "workflows", wf)):
            continue
        raw = gh("run", "list", "--repo", REPO, "--workflow", wf, "--limit", "6", "--json", "databaseId,status,conclusion,createdAt")
        if raw is None:
            bad.append(f"{label}: its run history could not be read.")
            continue
        done = [r for r in json.loads(raw) if r["status"] == "completed"]
        if not done:
            continue
        last = done[0]
        if last["conclusion"] not in ("success", "skipped"):
            bad.append(f"{label}: the last run ended as “{last['conclusion']}”.")
        log = gh("run", "view", str(last["databaseId"]), "--repo", REPO, "--log")
        if log:
            bad += log_problems(log, label)
    return bad


def week_ago(name):
    rev = subprocess.run(["git", "log", "-1", "--before=7 days ago", "--format=%H", "--", f"data/integrity/{name}"], capture_output=True, text=True, cwd=os.path.dirname(HERE)).stdout.strip()
    if not rev:
        return None
    r = subprocess.run(["git", "show", f"{rev}:data/integrity/{name}"], capture_output=True, text=True, cwd=os.path.dirname(HERE))
    try:
        return json.loads(r.stdout)
    except ValueError:
        return None


if __name__ == "__main__":
    now = dt.datetime.now(dt.timezone.utc)
    bad = files(DATA, week_ago, now) + runs(now)
    text = "## Tracker health: " + ("all working\n" if not bad else f"{len(bad)} problem(s)\n\n" + "\n".join("- " + x for x in bad) + "\n")
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        open(os.environ["GITHUB_STEP_SUMMARY"], "a").write(text)
    for x in bad:
        print("::error::" + x)
    sys.exit(1 if bad else 0)
