"""Decide what happens to every flag, so a person only sees the few that need judgment.

Each flag gets one outcome, and the reason is kept with it:
  publish   The publisher's own record says the paper is retracted, and 60 days on there is still no separate notice.
            That is checkable fact, so it goes on the site marked "checked automatically".
  settled   A notice has appeared since, or the record came back. Nothing left to report.
  routine   Ordinary housekeeping. Counted, not listed.
  wait      Too soon: a publisher gets 14 days to post a notice.
  ask       Anything that needs judgment: changed results, authors, disclosures, vanished papers. The strongest few go on
            ONE standing list, a single GitHub issue with tick boxes. Software never publishes these by itself.

Set AUTO_PUBLISH=0 to send the first group to the list as well.
"""
import datetime
import json
import math
import os
import re
import urllib.parse

import publish
from common import crossref, log, norm_doi, now_iso, openalex, today

AUTO_PUBLISH = os.environ.get("AUTO_PUBLISH", "1") == "1"
WAIT_DAYS = 14
STALE_DAYS = 60
SHOW = 5                 # per checker, so the list never holds more than 20
LABEL = "tracker-list"
TITLE = "Tracker: papers that need your decision"
NAMES = {"main": "Social science and psychology", "shadow": "Publisher records, every field", "wide": "Vanished papers and quiet text edits",
         "harvard": "Harvard Dataverse, before and after the outage"}
INTRO = ("Tick **Publish** or **Drop** under any paper. The tracker picks up your ticks on its next daily run, removes those papers and moves "
         "the next strongest ones up. Papers you leave alone go nowhere public.\n\n**Before publishing:** open the paper and check the change "
         "is real. The site says what changed, never why.\n")


def age(day):
    return (datetime.date.fromisoformat(today()) - datetime.date.fromisoformat(day[:10])).days


def notices(m, doi):
    """Separate notices only: a paper's mark on its own record isn't one."""
    return [u for u in m.get("updated-by") or [] if norm_doi(u.get("DOI")) != doi]


def dataset(item):
    """A finding about a repository's own dataset. Crossref doesn't hold those, and there is no publisher's notice to wait for."""
    return item["kind"] == "data" and item["doi"].startswith(("10.7910/", "10.3886/", "10.5061/", "10.17632/", "10.17605/"))


def decide(item, m):
    """item: doi, kinds (list), sev, day, summary, detail. m: Crossref's record right now, or None."""
    doi, what = item["doi"], " ".join(item["kinds"] + [item["summary"] or ""]).lower()
    if dataset(item):
        return ("routine", "not judged within 60 days; kept on file") if age(item["day"]) > STALE_DAYS + WAIT_DAYS else ("ask", "")
    ghost = item["kind"] == "ghost"
    if m is None and not ghost and not doi.startswith("no-doi:"):
        return "wait", "Crossref could not be asked"
    if m:
        cut = (datetime.date.fromisoformat(item["day"][:10]) - datetime.timedelta(days=45)).isoformat()
        for u in notices(m, doi):
            serious = u.get("type") in ("retraction", "withdrawal", "removal")
            if serious or ((u.get("updated") or {}).get("date-time") or "9999")[:10] >= cut:
                return "settled", f"a {u.get('type') or 'notice'} is now on record"
        if ghost and item["detail"].get("key") != "ghost-dead-doi":
            return "settled", "Crossref has the paper again"
    if "no separate notice after" in what:
        title = " ".join((m or {}).get("title") or [])
        own = any(norm_doi(u.get("DOI")) == doi and u.get("type") == "retraction" for u in (m or {}).get("updated-by") or [])
        if re.match(r"[\W_]*withdrawn\b", title, re.I) or not ((m or {}).get("volume") or (m or {}).get("page") or (m or {}).get("issue")):
            return "routine", "withdrawn before final publication"
        if re.match(r"[\W_]*retracted\b", title, re.I) or own:
            return ("publish" if AUTO_PUBLISH else "ask"), "the publisher marks it retracted and no separate notice is on record"
        return "settled", "the paper is no longer marked retracted"
    if "pubmed central marks this paper retracted" in what:
        return "routine", "PubMed lists a notice that Crossref lacks"
    if age(item["day"]) < WAIT_DAYS:
        return "wait", "giving the publisher time to post a notice"
    if age(item["day"]) > STALE_DAYS + WAIT_DAYS:
        return "routine", "not judged within 60 days; kept on file"
    return "ask", ""


def score(item):
    """What deserves a person's time first: how serious, how widely used, how well supported."""
    w = " ".join(item["kinds"] + [item["summary"] or ""]).lower()
    s = 10 * item["sev"] + 4 * math.log10(1 + (item.get("cites") or 0))
    s += 8 * ("reported number" in w or "direction" in w) + 6 * ("removed" in w and "author" in w) + 6 * ("author list" in w or "authors added or removed" in w)
    s += 7 * (item["kind"] == "ghost") + 3 * max(0, len(item["detail"].get("proof_it_existed") or []) - 1) + 3 * ("title" in w)
    return s - 4 * (w.strip() in ("abstract", "abstract removed"))


# ---------------------------------------------------------------- where flags live

class Changes:
    """The main tracker's and the wide watch's table."""
    def __init__(self, c):
        self.c = c

    def rows(self):
        for i, doi, kind, day, sev, s, d, e, iss in self.c.execute("""SELECT id, doi, kind, detected, severity, summary, detail, evidence, issue FROM changes
                WHERE status IN ('new','in review') AND severity>=2 ORDER BY severity DESC, detected DESC LIMIT 1500""").fetchall():
            yield {"id": i, "doi": doi, "kind": kind, "kinds": [], "day": day, "sev": sev, "summary": s, "detail": json.loads(d or "{}"),
                   "evidence": json.loads(e or "{}"), "issue": iss}

    def set(self, item, status):
        self.c.execute("UPDATE changes SET status=?, detail=? WHERE id=?", (status, json.dumps(item["detail"]), item["id"]))
        if status == "approved" and item.get("title"):
            self.c.execute("INSERT OR IGNORE INTO titles(doi,title) VALUES(?,?)", (item["doi"], item["title"][:500]))

    def unfile(self, item):
        self.c.execute("UPDATE changes SET issue=NULL, status='new' WHERE id=?", (item["id"],))


class Shadow:
    """The shadow watch's table."""
    def __init__(self, c):
        self.c = c

    def rows(self):
        for i, doi, day, sev, k, d, j, iss in self.c.execute("""SELECT id, doi, day, sev, kinds, detail, journal, issue FROM cand
                WHERE status IN ('new','in review') ORDER BY sev DESC, day DESC LIMIT 1500""").fetchall():
            yield {"id": i, "doi": doi, "kind": "shadow", "kinds": json.loads(k), "day": day, "sev": sev, "summary": "", "detail": json.loads(d or "{}"),
                   "evidence": {}, "issue": iss, "journal": j}

    def set(self, item, status):
        self.c.execute("UPDATE cand SET status=?, detail=? WHERE id=?", (status, json.dumps(item["detail"]), item["id"]))

    def unfile(self, item):
        self.c.execute("UPDATE cand SET issue=NULL, status='new' WHERE id=?", (item["id"],))


def background(items):
    """Citations, title and journal from OpenAlex, 50 papers a request."""
    dois = [x["doi"] for x in items if re.match(r"^10\.\d{4,9}/[^\s|,]+$", x["doi"])]
    out = {}
    for i in range(0, len(dois), 50):
        d = openalex("works", filter="doi:" + "|".join(dois[i:i + 50]), select="doi,title,cited_by_count,primary_location,authorships", **{"per-page": "50"})
        for w in (d or {}).get("results", []):
            out[norm_doi(w.get("doi"))] = w
    for x in items:
        w = out.get(x["doi"]) or {}
        x["cites"] = w.get("cited_by_count") or 0
        x["title"] = x["detail"].get("title") or x["detail"].get("title_after") or w.get("title") or x["doi"]
        x["journal"] = x.get("journal") or x["detail"].get("journal") or ((w.get("primary_location") or {}).get("source") or {}).get("display_name") or ""
        x["openalex"] = w


# ---------------------------------------------------------------- the list

def md(t, n=400):
    """Text from a publisher's record, made safe to show in an issue: no mentions, links, tags or hidden comments."""
    t = re.sub(r"\s+", " ", re.sub(r"<[^>]*>", "", str(t))).replace("<!--", "").replace("-->", "")
    return re.sub(r"([\\`*_\[\]<>|#])", r"\\\1", t).replace("@", "@\u200b")[:n]


def lines(source, x):
    d, out = x["detail"], []
    head = x["summary"] or ", ".join(x["kinds"]).capitalize() + " changed"
    link = f"https://doi.org/{x['doi']}" if not x["doi"].startswith("no-doi:") else None
    out.append(f"#### {md(x['title'], 160)}")
    out.append(f"**{md(head)}** \u00b7 {md(x['journal'], 80) or 'journal unknown'} \u00b7 cited {x['cites']:,} times \u00b7 found {x['day'][:10]}" + (f" \u00b7 [open the {'dataset' if dataset(x) else 'paper'}]({link})" if link else ""))
    for v in (d.get("what_changed") or [])[:3]:
        out.append(f"- {md(v)}")
    old = [a["author"]["display_name"] for a in (x["openalex"].get("authorships") or [])[:25]] if d.get("authors_after") else []
    if old:
        out += [f"- authors before: {md(', '.join(old))}", f"- authors now: {md(', '.join(map(str, d['authors_after'])))}"]
    if d.get("title_after") and "title" in x["kinds"]:
        out += [f"- title before: {md(x['openalex'].get('title') or 'unknown')}", f"- title now: {md(d['title_after'])}"]
    for k in ("proof_it_existed", "proof_it_is_gone", "authors_added", "authors_removed", "numbers_removed", "numbers_added", "page_status", "wording_similarity"):
        if d.get(k):
            out.append(f"- {k.replace('_', ' ')}: {md('; '.join(map(str, d[k])) if isinstance(d[k], list) else d[k])}")
    if dataset(x):
        for k in ("file", "version_before", "version", "released", "last_updated", "uploaded", "fingerprint_before", "fingerprint_now", "files", "sizes_before_only", "sizes_now_only",
                  "title_before", "title_now", "authors_before", "authors_now", "file_sizes_before_only", "changed", "compared_with", "first_missing", "reason_given", "check_first"):
            if d.get(k):
                out.append(f"- {k.replace('_', ' ')}: {md('; '.join(map(str, d[k][:8])) if isinstance(d[k], list) else d[k])}")
        if (x["evidence"] or {}).get("archived_page"):
            out.append(f"- [archived copy from before the outage]({x['evidence']['archived_page']})")
    if d.get("abstract_after") and "abstract" in x["kinds"]:
        out.append(f"- abstract now: {md(d['abstract_after'])}")
    out += [f"- [ ] Publish <!-- {source}:{x['id']}:p -->", f"- [ ] Drop <!-- {source}:{x['id']}:d -->", ""]
    return out


def section(body, source):
    m = re.search(rf"<!-- start:{source} -->(.*?)<!-- end:{source} -->", body or "", re.S)
    return m.group(1) if m else ""


def with_section(body, source, text):
    new = f"<!-- start:{source} -->\n{text}\n<!-- end:{source} -->"
    if section(body, source) or f"<!-- start:{source} -->" in (body or ""):
        a, b = body.index(f"<!-- start:{source} -->"), body.index(f"<!-- end:{source} -->") + len(f"<!-- end:{source} -->")
        return body[:a] + new + body[b:]
    return (body or INTRO).rstrip() + "\n\n" + new + "\n"


def ticks(text, source):
    """{id: 'approved' | 'rejected'} for ticked boxes. If both are ticked, leave the paper alone."""
    got = {}
    for i, a in re.findall(rf"- \[[xX]\][^\n]*?<!-- {source}:(\d+):([pd]) -->", text):
        got.setdefault(int(i), set()).add(a)
    return {i: "approved" if a == {"p"} else "rejected" for i, a in got.items() if len(a) == 1}


def close_old(store, items):
    """The first version opened one issue per flag. Honor any label on those, then close them: the list replaces them."""
    n = 0
    for x in items:
        if not x["issue"]:
            continue
        iss = publish.gh("GET", f"/issues/{x['issue']}")
        if not iss:
            continue
        lab = {l["name"] for l in iss.get("labels") or []}
        st = "approved" if "approved" in lab else "rejected" if "rejected" in lab else None
        if iss.get("state") == "open" and not publish.gh("PATCH", f"/issues/{x['issue']}", {"state": "closed", "state_reason": "completed" if st else "not_planned"}):
            continue
        store.unfile(x)
        x["issue"] = None
        if st:
            x["detail"]["checked"] = "person"
            store.set(x, st)
            x["done"] = True
        n += 1
    if n:
        log(f"review: closed {n} one-paper issues; the standing list replaces them")


def run(c, source):
    store = Shadow(c) if source == "shadow" else Changes(c)
    if not (publish.REPO and publish.TOKEN) or os.environ.get("TRACKER_REVIEW", "issues") != "issues":
        log("review: off (no GitHub token)")
        return
    items = list(store.rows())
    close_old(store, items)
    items = [x for x in items if not x.get("done")]

    # 1. Your ticks.
    publish.gh("POST", "/labels", {"name": LABEL, "color": "7E3343"})
    found = publish.gh("GET", f"/issues?labels={LABEL}&state=all&per_page=10&sort=created&direction=desc")
    if found is None:
        log("review: the list could not be read; nothing changed today")
        c.commit()
        return
    issue = next((i for i in found if i.get("state") == "open"), None)
    done = {}
    for i in found:
        done.update(ticks(section(i.get("body"), source), source))
    byid, tally = {x["id"]: x for x in items}, {}
    for i, st in done.items():
        x = byid.pop(i, None)
        if x:
            x["title"] = x["detail"].get("title") or x["detail"].get("title_after")
            x["detail"].update(checked="person", decided=today())
            store.set(x, st)
            tally["you " + ("published" if st == "approved" else "dropped")] = tally.get("you " + ("published" if st == "approved" else "dropped"), 0) + 1
    c.commit()

    # 2. Everything else.
    items = list(byid.values())
    background(items)
    items.sort(key=score, reverse=True)
    ask, looked = [], 0
    for x in items:
        sure = any("no separate notice after" in k for k in x["kinds"])
        old = age(x["day"]) >= WAIT_DAYS or dataset(x)
        if not sure and not old:
            tally["wait"] = tally.get("wait", 0) + 1
            continue                      # nothing to decide yet, so don't spend a lookup
        if looked >= 400 or (len(ask) >= SHOW and not sure and age(x["day"]) <= STALE_DAYS + WAIT_DAYS):
            tally["queued"] = tally.get("queued", 0) + 1
            continue
        looked += 1
        m = None if x["doi"].startswith("no-doi:") or dataset(x) else crossref("works/" + urllib.parse.quote(x["doi"], safe="/"))
        v, why = decide(x, (m or {}).get("message"))
        tally[v] = tally.get(v, 0) + 1
        if v == "ask":
            ask.append(x)
        elif v == "publish":
            x["detail"].update(checked="automatic", decided=today(), reason=why)
            store.set(x, "approved")
        elif v in ("settled", "routine"):
            x["detail"].update(set_aside=why, decided=today())
            store.set(x, "routine")
    c.commit()

    # 3. The list.
    text = f"## {NAMES[source]}\n" + ("\n".join(l for x in ask[:SHOW] for l in lines(source, x)) if ask else "Nothing needs you here today.")
    if issue:                            # read it again first, so a tick made while this was running isn't lost
        issue = publish.gh("GET", f"/issues/{issue['number']}") or issue
        if set(ticks(section(issue.get("body"), source), source)) - set(done):
            log("review: a new tick arrived during this run; the list will be refreshed next time")
            return
    body = with_section((issue or {}).get("body"), source, text)
    if issue:
        if body != issue.get("body"):
            publish.gh("PATCH", f"/issues/{issue['number']}", {"body": body})
    elif ask:
        publish.gh("POST", "/issues", {"title": TITLE, "body": body, "labels": [LABEL]})
    log(f"review ({source}): {tally}")
