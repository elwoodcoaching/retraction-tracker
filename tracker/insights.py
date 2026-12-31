"""Site sections added after the second review panel: vanishing papers,
publishers' openness, what corrections changed, and repeat retractions.
Each function returns a small dict for summary.json."""
import datetime
import json
import statistics

import master

from common import ensure_titles, reason_group

TODAY = lambda: datetime.date.today()

PUBLISHERS = [("hindawi", "Hindawi (Wiley)"), ("wiley", "Wiley"), ("blackwell", "Wiley"), ("elsevier", "Elsevier"),
              ("springer", "Springer Nature"), ("nature", "Springer Nature"), ("biomed central", "Springer Nature"),
              ("palgrave", "Springer Nature"), ("sage", "SAGE"), ("taylor", "Taylor & Francis"),
              ("routledge", "Taylor & Francis"), ("american psychological", "APA"), ("frontiers", "Frontiers"),
              ("mdpi", "MDPI"), ("plos", "PLOS"), ("public library", "PLOS"), ("oxford", "Oxford University Press"),
              ("cambridge", "Cambridge University Press"), ("emerald", "Emerald"), ("ios press", "IOS Press"),
              ("thieme", "Thieme"), ("de gruyter", "De Gruyter"), ("ieee", "IEEE"), ("national academy", "PNAS"),
              ("inderscience", "Inderscience"), ("igi global", "IGI Global")]


def publisher(name):
    n = (name or "").lower()
    for k, v in PUBLISHERS:
        if k in n:
            return v
    return (name or "Unknown").strip() or "Unknown"


def _days(a, b):
    try:
        return (datetime.date.fromisoformat(b[:10]) - datetime.date.fromisoformat(a[:10])).days
    except Exception:
        return None


def vanishing(c):
    """Papers removed or withdrawn, notices that explain nothing, and papers that came back."""
    rem = {}
    for doi, kind, d in c.execute("""SELECT n.target_doi, n.kind, n.date FROM notices n JOIN scope s ON s.doi=n.target_doi
                                     WHERE n.kind IN ('Withdrawal','Removal')"""):
        rem.setdefault(doi, {"how": set(), "date": None})["how"].add(kind.lower())
        if d and (not rem[doi]["date"] or d < rem[doi]["date"]):
            rem[doi]["date"] = d
    opaque = set()
    for doi, rs, d, pub in c.execute("""SELECT r.target_doi, r.reasons, r.date, r.publisher FROM rw r
                                         JOIN scope s ON s.doi=r.target_doi WHERE r.nature='Retraction'"""):
        if "Removed" in rs or "Temporary Removal" in rs:
            x = rem.setdefault(doi, {"how": set(), "date": None})
            x["how"].add("removed")
            x["date"] = x["date"] or d
        if "Limited or No Information" in rs:
            opaque.add(doi)
    by_year = {}
    for x in rem.values():
        y = (x["date"] or "")[:4] or "date unknown"
        by_year[y] = by_year.get(y, 0) + 1
    rep = {"checked": 0, "after": [], "before": 0}
    try:
        rep["checked"] = c.execute("SELECT COUNT(*) FROM republish").fetchone()[0]
        rows = c.execute("""SELECT r.doi, r.gone, r.match_doi, r.match_title, r.match_date, r.match_venue, r.title_sim,
                                   r.abs_sim, j.name FROM republish r JOIN scope s ON s.doi=r.doi
                            LEFT JOIN src j ON j.src=s.src WHERE r.match_doi IS NOT NULL""").fetchall()
        strong = [r for r in rows if not r[2].startswith(r[0].split(".pub")[0] + ".pub")
                  and ((r[6] or 0) >= 0.9 and ((r[7] or 0) >= 0.3 or r[7] in (None, 0.0)) or (r[7] or 0) >= 0.5)]
        after = [r for r in strong if r[1] and r[4] and r[4] > r[1]]
        rep["before"] = len(strong) - len(after)
        ensure_titles(c, [r[0] for r in after])
        # Papers that reappeared in a different journal first: a same-journal reappearance is usually
        # a corrected replacement or a publisher's duplicate.
        def related(a, b):
            """Same journal, or a sister title (e.g. "Sleep Medicine X" and "Sleep Medicine")."""
            a, b = (a or "").lower().strip(), (b or "").lower().strip()
            return bool(a and b) and (a == b or a.startswith(b) or b.startswith(a))
        diff = lambda r: not related(r[8], r[5])
        rep["elsewhere"] = sum(1 for r in after if diff(r))
        for doi, gone, md, mt, mdate, venue, ts, asim, j in sorted(after, key=lambda r: (diff(r), r[4]), reverse=True)[:25]:
            t = c.execute("SELECT title FROM titles WHERE doi=?", (doi,)).fetchone()
            rw = c.execute("SELECT reasons FROM rw WHERE target_doi=? AND nature='Retraction'", (doi,)).fetchone()
            rep["after"].append({"doi": doi, "title": t[0] if t else None, "journal": j, "gone": gone,
                                 "new_doi": md, "new_title": mt, "new_date": mdate, "new_venue": venue,
                                 "same_journal": related(j, venue),
                                 "reason": reason_group(rw[0]) if rw else None,
                                 "match": "same title" if (ts or 0) >= 0.9 else "same abstract, new title"})
        rep["after_total"] = len(after)
    except Exception:
        pass
    pages = {}
    try:
        pages = {s: n for s, n in c.execute("SELECT state, COUNT(*) FROM landing GROUP BY state")}
    except Exception:
        pass
    return {"removed_or_withdrawn": len(rem), "removed_by_year": sorted(by_year.items()),
            "no_explanation": len(opaque),
            "retract_and_replace": c.execute("""SELECT COUNT(DISTINCT r.target_doi) FROM rw r JOIN scope s ON s.doi=r.target_doi
                                                WHERE r.reasons LIKE '%Retract and Replace%'""").fetchone()[0],
            "republished": rep, "pages": pages,
            "vanished_flags": c.execute("SELECT COUNT(*) FROM changes WHERE kind='vanished'").fetchone()[0]}


def publishers(c, min_n=25):
    """How openly each publisher retracts: notices that say nothing, removals, time taken,
    and expressions of concern left open."""
    rows = c.execute("""SELECT r.target_doi, r.publisher, MIN(r.date), r.orig_date, GROUP_CONCAT(r.reasons, ';')
        FROM rw r JOIN scope s ON s.doi=r.target_doi WHERE r.nature='Retraction' GROUP BY r.target_doi""").fetchall()
    P = {}
    for doi, pub, d, od, rs in rows:
        p = P.setdefault(publisher(pub), {"n": 0, "limited": 0, "removed": 0, "days": [], "mill": 0})
        p["n"] += 1
        p["limited"] += "Limited or No Information" in rs
        p["removed"] += "Removed" in rs
        p["mill"] += reason_group(rs) == "paper mills and compromised peer review"
        dd = _days(od, d) if od and d else None
        if dd is not None and dd > 0 and not master.placeholder(doi, d, od):
            p["days"].append(dd)
    table = []
    for name, p in P.items():
        if p["n"] < min_n or name == "Unknown":
            continue
        table.append({"publisher": name, "retractions": p["n"], "no_explanation_pct": round(100 * p["limited"] / p["n"]),
                      "removed_pct": round(100 * p["removed"] / p["n"]), "paper_mill_pct": round(100 * p["mill"] / p["n"]),
                      "median_years": round(statistics.median(p["days"]) / 365.25, 1) if p["days"] else None})
    table.sort(key=lambda r: -r["retractions"])
    # Expressions of concern with no later retraction, correction or reinstatement.
    eoc = c.execute("""SELECT r.target_doi, MIN(r.date), r.publisher FROM rw r JOIN scope s ON s.doi=r.target_doi
                       WHERE r.nature='Expression of concern' AND r.date IS NOT NULL GROUP BY r.target_doi""").fetchall()
    open_, ages = [], []
    for doi, d, pub in eoc:
        later = c.execute("""SELECT 1 FROM rw WHERE target_doi=? AND nature IN ('Retraction','Reinstatement','Correction')
                             AND date>=? UNION SELECT 1 FROM notices WHERE target_doi=?
                             AND kind IN ('Retraction','Withdrawal','Removal','Correction') AND date>=?""",
                          (doi, d, doi, d)).fetchone()
        if not later:
            open_.append((doi, d, publisher(pub)))
            ages.append(_days(d, TODAY().isoformat()) / 365.25)
    by_pub = {}
    for _, _, p in open_:
        by_pub[p] = by_pub.get(p, 0) + 1
    oldest = sorted(open_, key=lambda x: x[1])[:10]
    ensure_titles(c, [x[0] for x in oldest])
    return {"table": table,
            "concerns": {"total": len(eoc), "open": len(open_),
                         "open_2y": sum(a > 2 for a in ages), "median_open_years": round(statistics.median(ages), 1) if ages else None,
                         "by_publisher": sorted(by_pub.items(), key=lambda x: -x[1])[:8],
                         "oldest": [{"doi": d, "since": s, "publisher": p,
                                     "title": (c.execute("SELECT title FROM titles WHERE doi=?", (d,)).fetchone() or [None])[0]}
                                    for d, s, p in oldest]}}


def correction_content(c):
    """What corrections changed, from the notices whose text could be read."""
    try:
        rows = c.execute("""SELECT t.cls, t.downgrade, substr(n.date,1,4) FROM notice_text t
            JOIN (SELECT notice_doi, MIN(date) date FROM notices GROUP BY notice_doi) n ON n.notice_doi=t.notice_doi""").fetchall()
    except Exception:
        return None
    total = len(rows)
    read = [r for r in rows if r[0] != "unread"]
    cnt = {}
    for cls, _, _ in read:
        cnt[cls] = cnt.get(cls, 0) + 1
    yearly = {}
    for cls, _, y in read:
        if y and y >= "2015":
            x = yearly.setdefault(y, {"year": y, "read": 0, "results": 0})
            x["read"] += 1
            x["results"] += cls == "results"
    serious = c.execute("""SELECT t.notice_doi, n.target_doi, n.date, substr(t.text,1,400) FROM notice_text t
        JOIN notices n ON n.notice_doi=t.notice_doi WHERE t.downgrade=1 ORDER BY n.date DESC""").fetchall()
    ensure_titles(c, [r[1] for r in serious])
    return {"notices": total, "read": len(read), "by_class": cnt,
            "yearly": sorted(yearly.values(), key=lambda x: x["year"]),
            "serious": [{"notice": a, "doi": b, "date": d,
                         "title": (c.execute("SELECT title FROM titles WHERE doi=?", (b,)).fetchone() or [None])[0]}
                        for a, b, d, _ in serious[:12]], "serious_total": len(serious)}


def repeat_authors(c, top=15):
    try:
        rows = c.execute("""SELECT id, name, n, dois FROM repeat_authors WHERE confirmed=1 ORDER BY n DESC""").fetchall()
        total = c.execute("SELECT COUNT(*), SUM(confirmed) FROM repeat_authors").fetchone()
        queued = c.execute("SELECT COUNT(*) FROM priority").fetchone()[0]
    except Exception:
        return None
    out = []
    for aid, name, n, dois in rows[:top]:
        groups = {}
        for d in json.loads(dois):
            rw = c.execute("SELECT GROUP_CONCAT(reasons,';') FROM rw WHERE target_doi=? AND nature='Retraction'", (d,)).fetchone()[0]
            g = reason_group(rw) if rw else None
            groups[g or "not stated"] = groups.get(g or "not stated", 0) + 1
        main = max(groups.items(), key=lambda x: x[1])[0]
        out.append({"name": name, "openalex": f"https://openalex.org/{aid}", "retractions": n, "main_reason": main})
    return {"authors": out, "total": total[0], "confirmed": total[1], "papers_queued": queued}
