"""Read what each correction notice says, and sort it by what it changed.

A correction can fix a typo or quietly rewrite a result. This step gets the
notice's own text and files it as one of:
  * results:    numbers, statistics, tables, figures' data, analyses, conclusions
  * authorship: an author added or removed
  * admin:      funding lines, affiliations, name spellings, typos, licences
  * unread:     no text could be found (never assumed to be minor)

The sort only orders what people look at first. Nothing is dropped because it
looks minor: "admin" notices stay in every count, and a notice that mentions
both admin and results wording is filed as results.

A "downgrade" candidate is a correction whose own wording describes a problem of the
kind that usually ends in a retraction (duplicated images, results that can't
be reproduced, fabricated or unreliable data, conclusions that no longer hold).
These go to the review queue only; many turn out to be honest production
errors, so the site never reports them as a count without review.

Text comes from OpenAlex (which holds the notice text for many publishers)
and, in the daily job, from the notice's own page when OpenAlex has none.
"""
import concurrent.futures as cf
import html
import re
import sys

from common import kv_get, kv_set, Budget, db, get, log, norm_doi, now_iso, openalex

RESULTS = re.compile(
    r"\b(table|tables)\s*\d|\bfig(ure)?s?\.?\s*\d+[a-z]?\b.{0,80}\b(data|values?|incorrect|wrong|erroneous|replaced)\b|"
    r"\b(coefficient|regression|p[- ]?values?|p\s*[<=>]|standard (error|deviation)|confidence interval|effect size|"
    r"odds ratio|hazard ratio|correlations?|statistically significant|significance|sample size|n\s*=\s*\d|"
    r"participants (were|was) (excluded|omitted|included)|coding error|error in the (data|analysis|analyses|calculation)|"
    r"re-?analy[sz]|recalculat|reran|mis-?coded|incorrect (values?|data|numbers?|estimates?)|"
    r"values? (was|were|is|are) (incorrect|wrong|reported incorrectly)|"
    r"conclusions? (has|have|was|were) (been )?(changed|revised|updated|modified))\b",
    re.I)
AUTHORSHIP = re.compile(
    r"\b(should (also )?(be|have been) (added|included|listed) as (an? )?(co-?)?authors?|"
    r"(was|were|has been|have been) (added|removed|omitted) (to|from|as) the author|"
    r"(added|removed) (as|from) (an? )?(co-?)?authors?|omitted from the author list|author list (has been|was) (updated|changed))",
    re.I)
ADMIN = re.compile(
    r"\b(funding|grant|acknowledge?ments?|affiliations?|orcid|spelt|spelled|misspell|spelling|typo(graphical)?|"
    r"licen[cs]e|copyright|open access|creative commons|data availability|corresponding author|e-?mail|"
    r"caption|heading|page numbers?|reference list|citation|declaration|competing interests?|conflicts? of interest|"
    r"author contributions?|keywords?|running head|publication date|supplementary)\b", re.I)
DOWNGRADE = re.compile(
    r"\b((image|panel|figure|blot|photo)s? (\w+ )?(was|were) (inadvertently |accidentally )?(duplicated|reused|re-used)|"
    r"(was|were) (inadvertently |accidentally )?(duplicated|reused|re-used) from (the )?(image|panel|figure|graph)|"
    r"could not be (reproduced|replicated)|not reproducible|(data|results|images?) (were|was) (fabricated|falsified)|"
    r"(fabricated|falsified) (data|results|images?)|(is|are|was|were) no longer (statistically )?significant|"
    r"(do|does|did) not support the (original )?conclusions?|conclusions? (no longer|do not) hold|"
    r"(results|conclusions) (are|were) (substantially|materially) (changed|different)|"
    r"raw data (could not|were not|was not|are not|is not) (be )?(available|provided|located|found))", re.I)
META_DESC = re.compile(r'<meta[^>]+(?:name|property)="(?:dc\.description|citation_abstract|og:description|description)"'
                       r'[^>]+content="([^"]{40,})"', re.I)


NEGATED = re.compile(r"[^.]*\b(do|does|did|will) not (affect|change|alter|impact|modify)[^.]*\.?", re.I)


QUOTED = re.compile(r"[\u201c\"][^\u201d\"]{10,400}[\u201d\"]")
CUE = re.compile(r"\b(error|errors|erroneous|incorrect|incorrectly|mistake|should (read|be|have)|corrected|correction|"
                 r"erratum|corrigendum|amend|omitted|inadvertent|regret|apologi[sz]e|was missing|updated)\b", re.I)


def classify(text):
    """Returns (class, downgrade). Titles in quotes are removed first, so a paper
    called "Detecting fabricated remorse" doesn't read as fabrication."""
    if not text or len(text.strip()) < 40:
        return "unread", 0
    t = QUOTED.sub(" ", " ".join(text.split()))
    if re.search(r"read through all the templates|pick the most relevant text template", t, re.I):
        return "unread", 0  # an unfilled publisher template, not the notice itself
    if not CUE.search(t):
        return "unread", 0  # no correction wording: a pointer or the paper's own abstract
    full = t
    t = NEGATED.sub(" ", t)
    down = int(bool(DOWNGRADE.search(t)))
    if AUTHORSHIP.search(t):
        return "authorship", down
    if RESULTS.search(t):
        return "results", down
    if ADMIN.search(full):
        return "admin", down
    return "other", down


def abstract(ii):
    if not ii:
        return None
    pos = sorted((p, w) for w, ps in ii.items() for p in ps)
    return " ".join(w for _, w in pos)


def _oa(chunk):
    return chunk, openalex("works", filter="doi:" + "|".join(chunk), select="doi,title,abstract_inverted_index",
                           **{"per-page": "50"})


def page_text(doi):
    """The notice's own page: its description meta tag, else its visible text."""
    raw = get(f"https://doi.org/{doi}", raw=True, timeout=40, tries=2,
              headers={"Accept": "text/html", "User-Agent": "Mozilla/5.0 (compatible; AsturiasIntegrityTracker/1.0)"})
    if not raw:
        return None
    h = raw[:600000].decode("utf-8", "replace")
    m = META_DESC.search(h)
    if m:
        return html.unescape(m.group(1))
    body = re.sub(r"(?is)<(script|style|nav|header|footer)[^>]*>.*?</\1>", " ", h)
    body = html.unescape(re.sub(r"<[^>]+>", " ", body))
    body = " ".join(body.split())
    i = body.lower().find("correction")
    return body[max(0, i - 200): i + 2500] if i >= 0 else None


def run(minutes, workers=4, pages=True, page_cap=3000):
    c = db()
    c.execute("""CREATE TABLE IF NOT EXISTS main.notice_text(notice_doi TEXT PRIMARY KEY, checked TEXT, src TEXT,
                 text TEXT, cls TEXT, downgrade INTEGER) WITHOUT ROWID""")
    b = Budget(minutes)
    todo = [r[0] for r in c.execute("""SELECT DISTINCT n.notice_doi FROM notices n JOIN scope s ON s.doi=n.target_doi
        WHERE n.kind='Correction' AND n.notice_doi NOT IN (SELECT notice_doi FROM notice_text)
        ORDER BY n.date DESC""")]
    log(f"noticetext: {len(todo)} correction notices to read")
    chunks = [todo[i:i + 50] for i in range(0, len(todo), 50)]
    with cf.ThreadPoolExecutor(workers) as ex:
        for start in range(0, len(chunks), workers * 10):
            if not b.left():
                break
            for chunk, d in ex.map(_oa, chunks[start:start + workers * 10]):
                if d is None:
                    continue
                got = {}
                for w in d.get("results", []):
                    got[norm_doi(w.get("doi"))] = abstract(w.get("abstract_inverted_index"))
                for doi in chunk:
                    t = got.get(doi)
                    cls, down = classify(t)
                    c.execute("INSERT OR REPLACE INTO notice_text VALUES(?,?,?,?,?,?)",
                              (doi, now_iso(), "openalex" if t else None, (t or "")[:4000], cls, down))
            c.commit()
    # One-time clean-up: until Dec. 24, 2026, notices the run had no time for were marked unreadable for good.
    if not kv_get(c, "late_fixed_notices"):
        c.execute("UPDATE notice_text SET src=NULL WHERE src='page-failed'")
        kv_set(c, "late_fixed_notices", 1)
    # Notices OpenAlex has no text for: read the notice's own page (daily job only).
    if pages:
        rows = [r[0] for r in c.execute("SELECT notice_doi FROM notice_text WHERE cls='unread' AND src IS NULL "
                                        "ORDER BY checked LIMIT ?", (page_cap,))]
        with cf.ThreadPoolExecutor(workers) as ex:
            for i in range(0, len(rows), 40):
                if not b.left(60):  # a notice that isn't read here is marked as unreadable for good
                    break
                for doi, t in zip(rows[i:i + 40], ex.map(page_text, rows[i:i + 40])):
                    cls, down = classify(t)
                    c.execute("UPDATE notice_text SET checked=?, src=?, text=?, cls=?, downgrade=? WHERE notice_doi=?",
                              (now_iso(), "page" if t else "page-failed", (t or "")[:4000], cls, down, doi))
                c.commit()
    log("noticetext: " + str(c.execute("SELECT cls, COUNT(*), SUM(downgrade) FROM notice_text GROUP BY cls").fetchall()))


if __name__ == "__main__":
    run(float(sys.argv[1]) if len(sys.argv) > 1 else 20)
