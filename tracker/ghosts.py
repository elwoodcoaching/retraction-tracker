"""Find papers that vanished, without needing the publisher's own page.

A paper is flagged only with BOTH kinds of evidence:
  proof of life     another index lists it, or other papers cite it at that volume and page
  proof of absence  it dropped out of an index that used to list it, or it falls in a hole in the page numbers,
                    and Crossref, asked directly by DOI and by title, no longer has it

Three checks:
  1. Census. Crossref reports how many papers it holds for each journal. About 190 requests cover every journal in every
     field. A journal whose total falls has lost papers, and moves to the front of the queue for check 2.
  2. Roll call. For journals with the highest retraction rates, take the full list of papers from Crossref, OpenAlex,
     Europe PMC (which includes PubMed) and the Directory of Open Access Journals. A paper that was on a list last time
     and is not on it now, twice in a row, is looked up directly.
  3. Page holes. Where one paper ends on page 112 and the next starts on 125, look for a paper starting on 113 in the
     other indexes and in the reference lists of the journal's own papers. A DOI number skipped at the same spot is
     further evidence. This works on old issues too. A paper that is still on the journal's site is recorded as a dead
     DOI, not as vanished.

A list is used only when it is complete: the number of papers received must match the number the index says it has.
"""
import collections
import datetime
import json
import re
import urllib.parse

import pagewatch
from common import crossref, get, kv_get, kv_set, log, norm_doi, now_iso, openalex, today

SCHEMA = """
CREATE TABLE IF NOT EXISTS main.gh_census(issn TEXT PRIMARY KEY, title TEXT, total INTEGER, seen TEXT, peak INTEGER, low INTEGER DEFAULT 0) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS main.gh_roll(issn TEXT, src TEXT, key TEXT, title TEXT, first TEXT, last TEXT, miss INTEGER DEFAULT 0,
  PRIMARY KEY(issn, src, key)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS main.gh_journal(issn TEXT PRIMARY KEY, title TEXT, papers INTEGER, retracted INTEGER, checked TEXT, why TEXT, holes INTEGER) WITHOUT ROWID;
"""
MAX_PAPERS = 12000     # bigger journals take too many requests for a weekly roll call
OFFENDERS = 150
WEEK = 7
MIN_DROP = 3
NAMES = {"crossref": "Crossref", "openalex": "OpenAlex", "epmc": "Europe PMC", "doaj": "Directory of Open Access Journals"}


def flat(t):
    return re.sub(r"\W+", "", re.sub(r"<[^>]+>", "", t or "").lower())


def bare(t):
    """A title without the RETRACTED/WITHDRAWN label a publisher may have added since."""
    return flat(re.sub(r"^\W*(retracted|withdrawn|removed|retraction)( article| notice| paper)?\W+", "", t or "", flags=re.I))


# ---------------------------------------------------------------- 1. census

def census(c, b):
    if kv_get(c, "gh_census_on") == today():
        return
    cur, n, dropped, rows, total = "*", 0, [], [], None
    while cur and b.left():
        d = crossref("journals", rows="1000", cursor=cur)
        if not d:
            break
        m = d["message"]
        total = m.get("total-results") or total
        for j in m.get("items", []):
            issn = (j.get("ISSN") or [None])[0]
            t = (j.get("counts") or {}).get("total-dois")
            if issn and t is not None:
                rows.append((issn, (j.get("title") or "")[:200], t))
        n += len(m.get("items", []))
        cur = m.get("next-cursor") if m.get("items") else None
    if not total or n < 0.99 * total:
        log(f"ghosts: census reached {n:,} of {total or 0:,} journals; a partial count is not used")
        return
    best = {}
    for issn, title, t in rows:     # some journals are listed more than once with different counts: keep the largest
        if t > best.get(issn, ("", -1))[1]:
            best[issn] = (title, t)
    for issn, (title, t) in best.items():
        p = c.execute("SELECT peak, low FROM gh_census WHERE issn=?", (issn,)).fetchone()
        peak = p[0] if p else t
        low = (p[1] + 1 if p else 0) if peak - t >= MIN_DROP else 0
        if low == 2:   # still short on a second day, so not a glitch in Crossref's own count
            dropped.append((issn, title, t, peak - t))
            c.execute("""INSERT INTO gh_journal(issn,title,papers,retracted,checked,why) VALUES(?,?,?,0,NULL,?)
                         ON CONFLICT(issn) DO UPDATE SET checked=NULL, why=excluded.why""",
                      (issn, title, t, f"lost {peak - t} papers from Crossref's count"))
            peak, low = t, 0
        c.execute("INSERT OR REPLACE INTO gh_census(issn,title,total,seen,peak,low) VALUES(?,?,?,?,?,?)",
                  (issn, title, t, today(), max(peak, t), low))
    kv_set(c, "gh_census_on", today())
    c.commit()
    log(f"ghosts: census of {n:,} of {total or 0:,} journals; {len(dropped)} lost papers {dropped[:5]}")


# ---------------------------------------------------------------- who to watch

def offenders(c, b):
    """Journals with the highest share of retracted papers, not just the most: small journals count too."""
    if (kv_get(c, "gh_offenders_on") or "") >= (datetime.date.today() - datetime.timedelta(days=30)).isoformat():
        return
    d = openalex("works", filter=f"is_retracted:true,type:article,publication_year:2010-{today()[:4]}",
                 group_by="primary_location.source.id", **{"per-page": "200"})
    ids = {g["key"].rsplit("/", 1)[-1]: g["count"] for g in (d or {}).get("group_by", []) if "/S" in str(g["key"])}
    out, keys = [], list(ids)
    for i in range(0, len(keys), 50):
        s = openalex("sources", filter="ids.openalex:" + "|".join(keys[i:i + 50]), **{"per-page": "50"})
        for x in (s or {}).get("results", []):
            n = x.get("works_count") or 0
            if x.get("issn_l") and x.get("type") == "journal" and 100 <= n <= MAX_PAPERS:
                out.append((ids[x["id"].rsplit("/", 1)[-1]] / n, x["issn_l"], x["display_name"][:200], n, ids[x["id"].rsplit("/", 1)[-1]]))
    for rate, issn, name, n, r in sorted(out, reverse=True)[:OFFENDERS]:
        c.execute("""INSERT INTO gh_journal(issn,title,papers,retracted,why) VALUES(?,?,?,?,'high retraction rate')
                     ON CONFLICT(issn) DO UPDATE SET papers=excluded.papers, retracted=excluded.retracted""", (issn, name, n, r))
    if out:
        kv_set(c, "gh_offenders_on", today())
    c.commit()
    log(f"ghosts: {len(out)} repeat-offender journals found")


# ---------------------------------------------------------------- the lists
# Each returns {key: paper} for one journal, or None if the list is incomplete. key is the DOI, or t:<title> without one.

def paper(doi, title, vol=None, issue=None, page=None, refs=None):
    doi = norm_doi(doi) if doi else None
    return doi or "t:" + flat(title)[:120], {"doi": doi, "title": title or "", "vol": str(vol or ""), "issue": str(issue or ""),
                                             "page": page or "", "refs": refs or []}


def windows(want, size=900):
    """Group publication years so each request returns close to a full page."""
    out, lo, n = [], None, 0
    for y in sorted(want):
        if lo is not None and n + want[y] > size:
            out.append((lo, prev))
            lo, n = None, 0
        lo, n, prev = y if lo is None else lo, n + want[y], y
    return out + ([(lo, prev)] if lo is not None else [])


def list_crossref(issn, b):
    """A few publication years at a time, checked against Crossref's total: long lists silently drop records."""
    got = {}
    d = crossref(f"journals/{issn}")
    if not d:
        return None
    want = {int(y): n for y, n in ((d["message"].get("breakdowns") or {}).get("dois-by-issued-year") or [])}
    for lo, hi in windows(want):
        yr, total = {}, 1
        for attempt in range(3):        # page order shifts between requests, so a second pass fills in what the first missed
            off = 0
            while off < total and len(yr) < total:
                if not b.left():
                    return None
                d = crossref(f"journals/{issn}/works", filter=f"from-pub-date:{lo},until-pub-date:{hi}", rows="1000", offset=str(off),
                             select="DOI,title,volume,issue,page,reference")
                if not d:
                    return None
                total = d["message"]["total-results"]
                if total > 9000:
                    return None
                for w in d["message"]["items"]:
                    refs = [(str(r.get("volume")), str(r.get("first-page")), r.get("journal-title") or "", r.get("article-title") or "",
                             r.get("year") or "", w["DOI"].lower()) for r in w.get("reference") or [] if r.get("volume") and r.get("first-page")]
                    k, v = paper(w["DOI"], (w.get("title") or [""])[0], w.get("volume"), w.get("issue"), w.get("page"), refs)
                    yr[k] = v
                off += 1000
            if len(yr) >= total:
                break
        if len(yr) < total:
            return None
        got.update(yr)
    return got


def list_openalex(issn, b):
    got, cur, total, n = {}, "*", None, 0
    while cur:
        d = b.left() and openalex("works", filter=f"primary_location.source.issn:{issn}", select="doi,title,biblio,primary_location", cursor=cur, **{"per-page": "200"})
        if not d:
            return None
        total = d["meta"]["count"] if total is None else total
        for w in d["results"]:
            bb = w.get("biblio") or {}
            k, v = paper(w.get("doi"), w.get("title"), bb.get("volume"), bb.get("issue"),
                         f"{bb['first_page']}-{bb.get('last_page') or bb['first_page']}" if bb.get("first_page") else "")
            v["url"] = (w.get("primary_location") or {}).get("landing_page_url")
            got[k] = v
        n += len(d["results"])
        cur = d["meta"].get("next_cursor") if d["results"] else None
    return got if n >= (total or 0) else None


def list_epmc(issn, b):
    got, cur, total, n = {}, "*", None, 0
    while True:
        d = b.left() and get("https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                             {"query": f'ISSN:"{issn}" AND SRC:MED', "format": "json", "resultType": "lite", "pageSize": "1000", "cursorMark": cur})
        if not d:
            return None
        total = d.get("hitCount", 0) if total is None else total
        res = (d.get("resultList") or {}).get("result") or []
        for w in res:
            k, v = paper(w.get("doi"), w.get("title"), w.get("journalVolume"), w.get("issue"), w.get("pageInfo"))
            got[k] = v
        n += len(res)
        nxt = d.get("nextCursorMark")
        if not res or not nxt or nxt == cur or n >= total:
            break
        cur = nxt
    return got if n >= total else None


def list_doaj(issn, b):
    got, page, total, n = {}, 1, None, 0
    while page <= 10:   # DOAJ serves at most 1,000 results this way
        d = b.left() and get(f"https://doaj.org/api/search/articles/issn%3A{issn}", {"page": page, "pageSize": 100})
        if not d:
            return None
        total = d.get("total", 0) if total is None else total
        res = d.get("results") or []
        for w in res:
            j = w.get("bibjson") or {}
            doi = next((i.get("id") for i in j.get("identifier") or [] if (i.get("type") or "").lower() == "doi"), None)
            jj = j.get("journal") or {}
            k, v = paper(doi, j.get("title"), jj.get("volume"), jj.get("number"),
                         f"{j['start_page']}-{j.get('end_page') or j['start_page']}" if j.get("start_page") else "")
            got[k] = v
        n += len(res)
        page += 1
        if not res or n >= total:
            break
    return got if n >= total else None


LISTS = {"crossref": list_crossref, "openalex": list_openalex, "epmc": list_epmc, "doaj": list_doaj}


# ---------------------------------------------------------------- is it really gone?

def whereabouts(doi, title):
    """Ask Crossref directly. 'here' = found, 'gone' = not found by DOI or by title, None = could not ask."""
    probe = crossref("works", rows="0")
    if not probe:
        return None
    if doi and crossref("works/" + urllib.parse.quote(doi, safe="/")):
        return "here"      # filed under another journal ID, or announced as retracted
    if len(flat(title)) < 20:
        return "here" if not doi else "gone"
    d = crossref("works", **{"query.bibliographic": title[:300], "rows": "5", "select": "DOI,title"})
    if not d:
        return None
    t = bare(title)
    return "here" if any(bare((w.get("title") or [""])[0])[:80] == t[:80] for w in d["message"]["items"]) else "gone"


def flag(c, issn, journal, p, summary, life, absence, key):
    ident = p["doi"] or f"no-doi:{issn}:{p['vol']}:{(p['page'] or '').split('-')[0]}:{flat(p['title'])[:40]}"
    if p["title"]:
        c.execute("INSERT OR IGNORE INTO titles(doi,title) VALUES(?,?)", (ident, p["title"][:500]))
    ok = pagewatch.log_change(c, ident, "ghost", 3 if len(life) > 1 else 2, summary,
                              {"journal": journal, "title": p["title"], "volume": p["vol"], "pages": p["page"],
                               "proof_it_existed": life, "proof_it_is_gone": absence},
                              {"doi_link": f"https://doi.org/{p['doi']}" if p["doi"] else None,
                               "before_approving": "open the journal's own contents page for that issue and check the paper isn't listed; then search the title, "
                                                   "since authors sometimes withdraw a paper to publish it elsewhere"}, key)
    return bool(ok)


# ---------------------------------------------------------------- 2. roll call

def roll_call(c, issn, journal, src, now, others):
    """Compare today's list with the last one. A paper must be missing on two roll calls before it is looked up."""
    day, found = today(), 0
    old = {k: (t, m) for k, t, m in c.execute("SELECT key, title, miss FROM gh_roll WHERE issn=? AND src=?", (issn, src))}
    gone = [k for k in old if k not in now]
    if len(old) >= 20 and len(gone) > 0.5 * len(old):
        log(f"ghosts: {journal}: {NAMES[src]} dropped {len(gone)} of {len(old)} papers at once; treated as a journal move, not vanished papers")
        return 0
    c.executemany("""INSERT INTO gh_roll(issn,src,key,title,first,last,miss) VALUES(?,?,?,?,?,?,0)
                     ON CONFLICT(issn,src,key) DO UPDATE SET last=excluded.last, miss=0""",
                  [(issn, src, k, v["title"][:300], day, day) for k, v in now.items()])
    titles = {bare(v["title"])[:80] for v in now.values()}
    for k in gone:
        title, miss = old[k]
        if bare(title)[:80] in titles:      # same paper under a new DOI on the same list
            c.execute("DELETE FROM gh_roll WHERE issn=? AND src=? AND key=?", (issn, src, k))
            continue
        c.execute("UPDATE gh_roll SET miss=miss+1 WHERE issn=? AND src=? AND key=?", (issn, src, k))
        if miss + 1 != 2:
            continue
        doi = None if k.startswith("t:") else k
        w = whereabouts(doi, title)
        if w is None:
            c.execute("UPDATE gh_roll SET miss=1 WHERE issn=? AND src=? AND key=?", (issn, src, k))  # ask again next time
        elif w == "gone":
            still = [NAMES[s] for s, lst in others.items() if s != src and lst and k in lst]
            found += flag(c, issn, journal, paper(doi, title)[1], f"Paper disappeared from {NAMES[src]}",
                          [f"listed in {NAMES[src]} on earlier checks"] + [f"still listed in {s}" for s in still],
                          [f"missing from {NAMES[src]} on two checks", "Crossref no longer has it by DOI or title"], "ghost-roll")
    return found


# ---------------------------------------------------------------- 3. page holes

def span(page):
    m = re.match(r"^\s*(\d{1,6})\s*[-\u2013\u2014]+\s*(\d{1,6})\s*$", page or "")
    if not m:
        return None
    a, z = m.group(1), m.group(2)
    if len(z) < len(a):
        z = a[:len(a) - len(z)] + z     # "1123-31" means 1123-1131
    a, z = int(a), int(z)
    return (a, z) if a <= z < a + 200 else None


def holes(papers, smallest=4, largest=60):
    """Gaps in the page run of each issue. An issue whose papers mostly leave gaps is numbered some other way: skip it."""
    issues = collections.defaultdict(list)
    for p in papers.values():
        s = span(p["page"])
        if s and p["vol"]:
            issues[(p["vol"], p["issue"])].append(s)
    out = []
    for (vol, iss), runs in issues.items():
        runs = sorted(set(runs))
        if len(runs) < 5:
            continue
        end, gaps = runs[0][1], []
        for a, z in runs[1:]:
            if smallest <= a - end - 1 <= largest:
                gaps.append((vol, iss, end + 1, a - 1))
            end = max(end, z)
        if len(gaps) <= max(2, 0.2 * len(runs)):
            out += gaps
    return out


def number_gaps(papers, smallest=8):
    """DOIs that a journal's own numbering skips: ...v12i3.16, ...v12i3.18. Returns the DOIs that should exist."""
    runs = collections.defaultdict(set)
    for p in papers.values():
        m = re.match(r"^(.*[^\d])(\d{1,3})$", p["doi"] or "")
        if m:
            runs[m.group(1)].add((int(m.group(2)), len(m.group(2)) if m.group(2)[0] == "0" else 0))
    out = set()
    for stem, nums in runs.items():
        have, pad = {n for n, _ in nums}, max(w for _, w in nums)
        gap = [n for n in range(min(have), max(have)) if n not in have]
        if len(have) >= smallest and len(gap) <= max(2, 0.15 * len(have)):
            out |= {f"{stem}{str(n).zfill(pad)}" for n in gap}
    return out


def between(papers, vol, iss, a, z, missing):
    """The skipped DOI that belongs in this page hole: the one numbered between the papers on either side."""
    side = {}
    for p in papers.values():
        s = span(p["page"])
        if s and (p["vol"], p["issue"]) == (vol, iss):
            side[s[1] + 1 if s[1] + 1 == a else s[0]] = p["doi"] or ""
    pair = [re.match(r"^(.*[^\d])(\d{1,3})$", side.get(x, "")) for x in (a, z + 1)]
    if all(pair) and pair[0].group(1) == pair[1].group(1) and int(pair[1].group(2)) - int(pair[0].group(2)) == 2:
        d = f"{pair[0].group(1)}{str(int(pair[0].group(2)) + 1).zfill(len(pair[0].group(2)) if pair[0].group(2)[0] == '0' else 0)}"
        return d if d in missing else None
    return None


def still_online(c, url):
    """If an index gives the paper's address on the journal's site, is it still there? None = no address, or blocked."""
    if not url or re.search(r"europepmc|ncbi|arxiv|semanticscholar|doaj|doi\.org", url):
        return None
    code, body = 0, b""
    try:
        code, _, body = fetch(url)
    except Exception:
        return None
    return True if code == 200 and len(body) > 2000 else False if code in (404, 410) else None


def fetch(url):
    import urllib.request, urllib.error
    from common import UA
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=30) as r:
            return r.status, r.geturl(), r.read(400000)
    except urllib.error.HTTPError as e:
        return e.code, url, b""


def same_journal(a, b):
    """Reference lists abbreviate journal names, so compare word starts: 'J Intell Fuzzy Syst'."""
    wa, wb = ([w for w in re.findall(r"[a-z]+", x.lower()) if w not in ("the", "of", "and", "for", "in", "on")] for x in (a, b))
    return bool(wa and wb) and len(wa) == len(wb) and all(x.startswith(y) or y.startswith(x) for x, y in zip(wa, wb))


def fill_holes(c, issn, journal, lists, cap=40):
    base = lists.get("crossref")
    if not base:
        return 0, 0
    gaps, skipped = holes(base), number_gaps(base)
    cited = collections.defaultdict(list)
    for p in base.values():
        for vol, first, jt, at, yr, by in p["refs"]:
            if same_journal(jt, journal):
                cited[(vol, first)].append((at, by))
    have = {bare(p["title"])[:80] for p in base.values()}
    where = collections.defaultdict(list)
    for s, lst in lists.items():
        if s != "crossref" and lst:
            for p in lst.values():
                sp = re.match(r"\s*(\d+)", p["page"] or "")
                if sp and p["vol"]:
                    where[(p["vol"], sp.group(1))].append((s, p))
    found = asked = 0
    for vol, iss, a, z in gaps:
        hits = [(s, p) for s, p in where.get((vol, str(a)), []) + where.get((vol, str(a + 1)), [])
                if bare(p["title"])[:80] not in have and (not iss or not p["issue"] or p["issue"] == iss)]
        cites = cited.get((vol, str(a)), []) + cited.get((vol, str(a + 1)), [])
        title = next((p["title"] for _, p in hits if p["title"]), "") or next((t for t, _ in cites if t), "")
        if not (hits or cites) or bare(title)[:80] in have or len(flat(title)) < 20 or asked >= cap:
            continue
        asked += 1
        doi = next((p["doi"] for _, p in hits if p["doi"]), None)
        if whereabouts(doi, title) != "gone":
            continue
        life = [f"listed in {NAMES[s]}" for s in sorted({s for s, _ in hits})]
        by = sorted({x for _, x in cites})
        if by:
            life.append(f"cited by {len(by)} paper{'s' if len(by) > 1 else ''} in the same journal, e.g. https://doi.org/{by[0]}")
        gone = [f"volume {vol}, issue {iss or '?'} skips pages {a} to {z}", "Crossref has no such paper by DOI or title"]
        slot = between(base, vol, iss, a, z, skipped)
        if slot:
            gone.append(f"the journal's DOI numbering skips the one that belongs here: {slot}")
            doi = doi or slot
        online = still_online(c, next((p["url"] for _, p in hits if p.get("url")), None))
        if online:      # the paper is there, only its DOI is broken: worth recording, not a vanished paper
            pagewatch.log_change(c, doi or f"no-doi:{issn}:{vol}:{a}", "ghost", 1, "Paper is online but its DOI does not work",
                                 {"journal": journal, "title": title, "proof_it_existed": life, "proof_it_is_gone": gone}, {}, "ghost-dead-doi")
            continue
        if online is False:
            gone.append("its page on the journal's site is missing")
        found += flag(c, issn, journal, {"doi": doi, "title": title, "vol": vol, "page": f"{a}-{z}"},
                      "Paper missing from a journal's page run", life, gone, "ghost-hole")
    return len(gaps), found


# ---------------------------------------------------------------- run

def run(c, b):
    c.executescript(SCHEMA)
    census(c, b)
    offenders(c, b)
    cut = (datetime.date.today() - datetime.timedelta(days=WEEK)).isoformat()
    todo = c.execute("""SELECT issn, title, why FROM gh_journal WHERE checked IS NULL OR checked<?
                        ORDER BY why LIKE 'lost%' DESC, checked IS NOT NULL, checked, retracted*1.0/MAX(papers,1) DESC""", (cut,)).fetchall()
    done = flagged = 0
    for issn, title, why in todo:
        if not b.left():
            break
        lists = {s: fn(issn, b) for s, fn in LISTS.items()}
        if not b.left():
            break           # half-finished: do this journal again next time
        n = sum(roll_call(c, issn, title, s, lst, lists) for s, lst in lists.items() if lst)
        gaps, m = fill_holes(c, issn, title, lists)
        c.execute("UPDATE gh_journal SET checked=?, holes=?, why='high retraction rate' WHERE issn=?", (today(), gaps, issn))
        c.commit()
        done, flagged = done + 1, flagged + n + m
        log(f"ghosts: {title}: " + ", ".join(f"{s} {len(l) if l else 'n/a'}" for s, l in lists.items()) + f"; {gaps} page holes, {n + m} flagged")
    log(f"ghosts: {done} of {len(todo)} journals due were checked; {flagged} papers flagged")


def stats(c):
    q = lambda s: c.execute(s).fetchone()[0]
    return {"journals_counted": q("SELECT COUNT(*) FROM gh_census"), "journals_roll_called": q("SELECT COUNT(*) FROM gh_journal WHERE checked IS NOT NULL"),
            "papers_on_the_roll": q("SELECT COUNT(DISTINCT key) FROM gh_roll"), "page_holes": q("SELECT COALESCE(SUM(holes),0) FROM gh_journal"),
            "flagged": q("SELECT COUNT(*) FROM changes WHERE kind='ghost'")}
