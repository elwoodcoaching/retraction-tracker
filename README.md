# Integrity tracker

Tracks corrections, retractions and expressions of concern in every field, and
flags papers that change or disappear after publication with no notice. Full-text
checks still cover social science and psychology only. Runs once a day as a GitHub Action (`.github/workflows/integrity-tracker.yml`).
The site's `integrity.html` (in the private site repo) reads the files in
`data/integrity/` from this repo.

## One-time setup

This repo is public so GitHub runs it free every day. Nothing private lives here:
the working database is stored encrypted, and papers flagged for review open as
issues in the private site repo, not here.

1. Upload these files to the new public repo (including the hidden `.github` folder).
2. Add three repository secrets (**Settings → Secrets and variables → Actions**):
   - `OPENALEX_API_KEY`: your OpenAlex key.
   - `STATE_KEY`: any long password you make up. It encrypts the database. Keep a
     copy somewhere safe; if it's lost, the tracker starts over.
   - `REVIEW_TOKEN`: a fine-grained GitHub token that can open issues in the private
     site repo (see below). Without it the tracker still runs, but opens no review issues.
   - Optional: `S2_API_KEY`, `DATA_GOV_KEY`, `COURTLISTENER_TOKEN`.
3. **Settings → Actions → General → Workflow permissions → Read and write permissions.**
4. **Actions → Integrity tracker → Run workflow.** After that it runs daily at 08:23 UTC.

**Making the review token.** Profile picture → Settings → Developer settings →
Personal access tokens → Fine-grained tokens → Generate new token. Repository access:
"Only select repositories" → the private site repo. Permissions: Issues → Read and
write. Copy the token into the `REVIEW_TOKEN` secret here.

## What each daily run does

| Step | Script | Time budget |
| --- | --- | --- |
| Announced notices from Crossref and Retraction Watch (corrections, retractions, withdrawals, removals, concerns) | `notices.py` | 30 min |
| One master list of retracted papers from Crossref, Retraction Watch and PubMed, each counted once; every retraction figure on the site reads it | `master.py` (runs inside `notices.py`) | seconds |
| Papers pulled quietly: marked retracted or withdrawn with no separate notice, listed by PubMed or Retraction Watch but not by the publisher, and notices nobody linked to their paper | `quiet.py` (runs inside `notices.py`) | 6 of those min |
| List of papers in scope from OpenAlex (about 10.8 million) | `scope.py` | 50 min |
| Publisher metadata re-filed with Crossref, compared with the last copy | `metawatch.py` | 35 + 35 min |
| Full text of widely cited open-access papers, two rereads for every new paper; prominent papers and repeat-retraction authors' papers first | `textwatch.py` | 60 min |
| Archived versions in the Wayback Machine, screened by fingerprint, then compared (finds changes already made) | `history.py` | 60 min |
| Who funded corrected and retracted papers (Crossref funder records plus OpenAlex) | `funding.py` | 10 min |
| Prominent papers and authors (citations, author h-index) | `prominence.py` | 15 min |
| Authors with two or more retractions; their other papers go to the front of the checks | `people.py` | 10 min |
| What each correction notice says (results, authorship, admin, unread) | `noticetext.py` | 15 min |
| Withdrawn and removed papers, papers republished after retraction, watched pages that disappear | `vanish.py` | 25 min |
| Where retracted papers travelled: citing sentences (Semantic Scholar), Federal Register, court opinions, congressional documents, news | `downstream.py` | 20 min |
| Site data and review issues | `publish.py` | a few min |

Work left over is picked up the next day. Expected ramp-up:
- the notices fill in on the first one or two runs;
- the full list of papers in scope takes about a week;
- a first metadata version for every paper takes about two weeks;
- a first full-text pass takes about a month.

The working database (four SQLite files) is kept, encrypted, as files on a release called
`tracker-state`, not in the repo. Don't delete that release, or the tracker
starts over.

## The three daily jobs

| Job | Covers | Finds |
| --- | --- | --- |
| Integrity tracker | Notices in every field; text and page checks in social science and psychology | Announced retractions and corrections, quiet text edits |
| Shadow watch (`globalwatch.py`) | Every journal article and conference paper in Crossref | Records quietly changed; papers marked retracted with no separate notice after 60 days (shown in the "Pulled quietly" table) |
| Wide watch (`widewatch.py`) | Papers in the 200 journals with the most retractions, and the most-cited papers in every field | Pages, PDFs and DOI records that vanish or gain a label; pages already gone when first checked |
| Vanished papers (`ghosts.py`, runs inside the wide watch) | A daily count of papers in every journal Crossref lists; weekly full lists for the 150 journals with the highest retraction rates | Papers dropped from an index, papers missing from a journal's page and DOI numbering, including in old issues |
| Quiet edits (`deepread.py`, runs beside the wide watch) | PubMed Central's daily list of about 9 million papers; sentence-level fingerprints of up to 200,000 most-cited archive papers, 100,000 most-cited web PDFs and 2,000 new papers a day | Changed numbers, reversed findings, author and disclosure changes, papers removed from the archive |

**Papers marked on their own record.** Elsevier often labels a paper RETRACTED or WITHDRAWN on its own Crossref
record, dated with the paper's publication date. These are dated by the linked notice if there is one, otherwise by
the day the record was re-filed. `seed/marks.csv.gz` holds dates worked out for June to December 2026, and
`seed/known_2026-12-20.txt.gz` lists papers already marked by then, which stay undated. Records titled only
"WITHDRAWN" are pulled meeting abstracts and are not counted.

**Batches.** A notice covering 20 or more papers is listed by the day it was registered, since a journal can announce
one weeks earlier.

## Reviewing flags

`autoreview.py` runs at the end of each job and decides what happens to every flag:

- **Routine or settled** (a typo, a batch refiling, a notice that has since appeared): set aside, with the reason kept.
- **Pulled quietly**: papers the public record already settles go straight into the site's "Pulled quietly" table, from
  `quiet.py`, after 60 days: marked retracted or withdrawn with no separate notice, or listed as retracted by PubMed or
  Retraction Watch while the publisher's own record shows nothing. An entry comes off when a notice is linked.
- **Needs a person:** the strongest few go on one standing issue in the private site repo, "Tracker: papers that need
  your decision". Tick **Publish** or **Drop** under each. Publishers get 14 days to post a notice before a paper is listed.

## Costs and limits

- **GitHub Actions minutes.** Free and unlimited, because this repo is public.
- **OpenAlex.** OpenAlex lists a small per-request price. One full pass over the
  scope is about 54,000 requests, spread across several days.
- **Full-text checks.** Only open-access PDFs can be checked. Some publishers
  block automated downloads, and those papers are skipped after three failures.
- **What a flag means.** A flag records that a paper changed without a notice.
  It doesn't say who changed it or why, and some silent fixes are benign.

## How change types are used

Each flag carries a type (numbers, wording, authors, references, file
replaced, copy removed). The type only orders the review queue. It never
removes a flag: a change to numbers, authors or references is always flagged,
whatever else changed with it, and a file swapped for a very different one is
logged as a replacement rather than skipped. Comparisons run on normalized
text, so re-typesetting a file can't hide a changed number. Prominent papers
are checked first and rechecked weekly, and their review issues are marked
[PROMINENT].

## Optional keys for the downstream step

Add any of these as repository secrets (Settings > Secrets and variables > Actions). Each is free; without one, that source is skipped.

- `S2_API_KEY`: a Semantic Scholar API key, for faster citation-sentence lookups (works without, slowly).
- `COURTLISTENER_TOKEN`: a CourtListener API token, for court opinions.
- `DATA_GOV_KEY`: an api.data.gov key, for congressional hearings and reports (GovInfo).

Federal Register and GDELT need no key. GDELT allows one request every five seconds, so only the most-cited papers are checked for news. Every policy, court or news match is a candidate until a person confirms the document relies on the paper.

## Comparing like with like

- **Funders** (`funders_adj.py`, run by `publish.py`): each funder's retractions
  are compared with papers of the same field, period (2005-14, 2015-19,
  2020-25) and countries. Raw rates mostly reflect where and when a funder's
  papers come from; the like-for-like ratio is the one to quote.
- **Correction rate**: a second line leaves out batches (one journal correcting
  15 or more older papers in a month, usually licence, funding or declaration
  sweeps). Batches stay in every count; the line shows the underlying trend.
- **Retraction reasons**: "fabrication or misconduct" holds only notices that
  say so outright. "Concerns about data" and "unreliable results" are their own
  group, so a concern is never reported as a proven fabrication.
- **Self-referential notices**: some publishers mark a retracted paper as its
  own notice, dated with the paper's publication date. These are left undated.
- Retraction Watch enters the paper's own date when a notice has none, and the posting date for about 7,200 IEEE conference
  papers from 2009-2012. `master.placeholder` ignores both, so those papers have no date unless another source gives one.
- **Retractions Report**: an up or down arrow appears only when the change from
  the previous 30 days is larger than chance (exact test, p < 0.05).

## Past changes from Crossref's yearly copies

`snapshot_diff.py` compares Crossref's yearly public data files to find
metadata changes going back to 2020. It runs once on a rented machine; see
`SNAPSHOTS.md`.

## Retractions Report

`report.py` builds the data for the Retractions Report (last 30 days, with
the prominent cases and federal funding). The GIF template lives outside the
site, in the report kit.
