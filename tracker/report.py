"""Retractions Report: a short, regular touch-base on retractions and
corrections in social science and psychology, for posting on X.

Uses the tracker's own code and database. With a full tracker database it
just tops it up; in a fresh workspace it pulls the last 25 months of notices,
enough for the 12-month rate. Writes report.json for the GIF and post.

    python report.py OUTDIR [--days 30]
"""
import datetime as dt
import json
import os
import sys

import notices
import publish
from common import Budget, db, ensure_titles, kv_get, log, reason_group, today

def refresh(c):
    """Bring the notices up to date."""
    if kv_get(c, "notices_since"):
        notices.run(30)  # incremental: only notices indexed since the last run
        return
    # Fresh workspace: the last 25 months, one month at a time.
    notices.pull_retraction_watch(c)
    b = Budget(90)
    start = (dt.date.today().replace(day=1) - dt.timedelta(days=760)).replace(day=1)
    for t in notices.TYPES:
        m = start
        while m <= dt.date.today():
            nxt = (m + dt.timedelta(days=32)).replace(day=1)
            flt = f"update-type:{t},from-created-date:{m},until-created-date:{nxt - dt.timedelta(days=1)}"
            notices._pull_window(c, b, flt, f"rep_{t}_{m}")
            m = nxt
    notices.classify_unknown_targets(c, Budget(60))


def window_counts(c, a, b):
    """Retractions (distinct papers) and corrections on in-scope papers, a <= date < b, from Crossref."""
    retr = {r[0] for r in c.execute("""SELECT n.target_doi FROM notices n JOIN scope s ON s.doi=n.target_doi
        WHERE n.kind='Retraction' AND n.date>=? AND n.date<?""", (a, b))}
    # Crossref only: the Retraction Watch database runs weeks behind, which would
    # make the latest window look lower than the one before it.
    corr = c.execute("""SELECT COUNT(*) FROM notices n JOIN scope s ON s.doi=n.target_doi
        WHERE n.kind='Correction' AND n.date>=? AND n.date<?""", (a, b)).fetchone()[0]
    return retr, corr


def changed(now, before):
    """Two-sided test of whether two counts from equal windows differ by more than
    chance (exact binomial on now out of now+before). Small monthly swings are
    mostly noise; the report only shows an arrow when this says otherwise."""
    from math import comb
    n = now + before
    if n == 0:
        return False, 1.0
    p = sum(comb(n, k) for k in range(n + 1) if abs(k - n / 2) >= abs(now - n / 2)) / 2 ** n
    return p < 0.05, round(min(1.0, p), 3)


def run(outdir, days=30):
    c = db()
    refresh(c)
    end = dt.date.today()  # window ends yesterday (exclusive of today)
    a, b = (end - dt.timedelta(days=days)).isoformat(), end.isoformat()
    pa = (end - dt.timedelta(days=2 * days)).isoformat()
    retr, corr = window_counts(c, a, b)
    retr0, corr0 = window_counts(c, pa, a)
    # Most-cited paper retracted in the window.
    top = None
    if retr:
        ensure_titles(c, list(retr))
        r = c.execute(f"""SELECT s.doi, s.cites, s.year, t.title, j.name FROM scope s LEFT JOIN titles t ON t.doi=s.doi
            LEFT JOIN src j ON j.src=s.src WHERE s.doi IN ({','.join('?' * len(retr))})
            ORDER BY s.cites DESC LIMIT 1""", list(retr)).fetchone()
        if r:
            top = {"doi": r[0], "cites": r[1], "year": r[2], "title": r[3], "journal": r[4]}
    # Prominent papers or people corrected or retracted in the window (see prominence.py).
    prom = []
    try:
        import prominence
        prominence.run(10)
        try:
            import noticetext
            noticetext.run(5)
        except Exception as e:
            log(f"report: notice text step skipped ({e})")
        for d, k, doi, cites, ta, th, nd in c.execute("""SELECT n.date, n.kind, n.target_doi, p.cites, p.top_author, p.top_h,
                n.notice_doi FROM notices n JOIN prominence p ON p.doi=n.target_doi
                WHERE p.prominent=1 AND n.date>=? AND n.date<? ORDER BY (n.kind='Retraction') DESC, p.cites DESC LIMIT 5""", (a, b)):
            nt = c.execute("SELECT cls, downgrade, text FROM notice_text WHERE notice_doi=?", (nd,)).fetchone() \
                if c.execute("SELECT 1 FROM sqlite_master WHERE name='notice_text'").fetchone() else None
            ensure_titles(c, [doi])
            t = c.execute("SELECT title FROM titles WHERE doi=?", (doi,)).fetchone()
            pr = c.execute("SELECT authors FROM prominence WHERE doi=?", (doi,)).fetchone()
            names = [x["name"] for x in json.loads(pr[0] or "[]")] if pr else []
            prom.append({"date": d, "kind": k, "doi": doi, "cites": cites, "top_author": ta, "top_h": th,
                         "first_author": names[0] if names else None, "n_authors": len(names),
                         "notice": nd, "changed": (nt[0] if nt else "unread"), "serious": bool(nt and nt[1]),
                         "notice_text": (nt[2][:600] if nt and nt[2] else None),
                         "title": t[0] if t else None})
    except Exception as e:
        log(f"report: prominence step skipped ({e})")
    # US federal funding among this window's retractions (see funding.py).
    fed = 0
    try:
        import funding
        funding.run(5)
        if retr:
            fed = c.execute(f"SELECT COUNT(*) FROM funding WHERE federal!='[]' AND doi IN ({','.join('?' * len(retr))})", list(retr)).fetchone()[0]
    except Exception as e:
        log(f"report: funding step skipped ({e})")
    # Most common reason among in-scope retractions logged by Retraction Watch in the last 90 days.
    since90 = (end - dt.timedelta(days=90)).isoformat()
    reasons = {}
    for (rs,) in c.execute("""SELECT r.reasons FROM rw r JOIN scope s ON s.doi=r.target_doi
                              WHERE r.nature='Retraction' AND r.date>=?""", (since90,)):
        g = reason_group(rs)
        if g:
            reasons[g] = reasons.get(g, 0) + 1
    # 12-month correction rate on papers at least a year old (same measure as the site).
    rate = publish.rates(c, publish.papers_by_year(c))
    now_rate = rate[-1] if rate else None
    year_ago = next((r for r in rate if r["month"] == f"{int(now_rate['month'][:4]) - 1}{now_rate['month'][4:]}"), None) if now_rate else None
    rep = {
        "date": today(), "window": [a, b], "days": days,
        "retractions": len(retr), "retractions_prev": len(retr0),
        "corrections": corr, "corrections_prev": corr0,
        "retractions_changed": changed(len(retr), len(retr0)), "corrections_changed": changed(corr, corr0),
        "compared_with": "the previous %d days" % days,
        "top": top, "prominent": prom, "federal_retractions": fed, "reasons_90d": sorted(reasons.items(), key=lambda x: -x[1]),
        "rate": [{"month": r["month"], "c": r["Correction"], "cb": r["CorrectionNoBatch"], "c3": r["CorrectionOld"]} for r in rate if r["month"] >= "2019-01"],
        "rate_now": now_rate and now_rate["Correction"], "rate_year_ago": year_ago and year_ago["Correction"],
        "rate_now_nobatch": now_rate and now_rate["CorrectionNoBatch"],
        "rate_year_ago_nobatch": year_ago and year_ago["CorrectionNoBatch"],
    }
    os.makedirs(outdir, exist_ok=True)
    with open(os.path.join(outdir, "report.json"), "w") as f:
        json.dump(rep, f, indent=1)
    log(f"report: {len(retr)} retractions, {corr} corrections in the last {days} days")
    return rep


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "report"
    days = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 30
    run(out, days)
