# Comparing Crossref's yearly copies

Crossref releases a full copy of its metadata once a year, back to 2020. The
2026 copy is about 208 GB compressed and holds nearly 180 million records.
Comparing an older copy with a newer one shows every social-science paper
whose authors, title, abstract or reference list changed in between, and
whether a correction or retraction explains it.

This is too big for GitHub Actions, so it runs once on a rented machine.

## What you need

- A Linux machine with 8+ cores and about 600 GB of disk, for one weekend.
  For example: a cloud server at Hetzner, DigitalOcean or AWS.
- One way to get the files:
  - **Academic Torrents** (free): the latest file is at
    https://doi.org/10.13003/nggf-vt1j. Older years are linked from Crossref's
    public data file page.
  - **AWS** (pay the download cost): the bucket `api-snapshots-reqpays-crossref`,
    "Requester Pays". On an AWS server in the same region the cost is small.

Pick two or three years spread apart, for example 2021, 2023 and 2026.

## Steps

```bash
# On the rented machine
sudo apt-get install -y python3 aria2
git clone <your repo> && cd <your repo>/tracker

# 1. Get the tracker's database (the "tracker-state" release on GitHub)
#    and export the list of papers in scope
mkdir -p ../state && cd ../state && gh release download tracker-state --pattern '*.zst' && zstd -d --rm *.zst && cd ../tracker
TRACKER_STATE=../state python3 snapshot_diff.py export-scope scope_dois.txt

# 2. For each year: download, unpack, fingerprint, then delete to free space
aria2c --seed-time=0 <torrent or magnet for that year>
tar -xf <file>.tar -C /data/crossref-2021
TRACKER_STATE=../state python3 snapshot_diff.py fingerprint /data/crossref-2021 fp2021.sqlite --scope scope_dois.txt
rm -rf /data/crossref-2021 <file>.tar
# repeat for 2023 and 2026

# 3. Compare pairs of years (older first)
TRACKER_STATE=../state python3 snapshot_diff.py diff fp2021.sqlite fp2026.sqlite changes_2021_2026.jsonl

# 4. Load the candidates into the review queue, then upload the database again
TRACKER_STATE=../state python3 snapshot_diff.py import changes_2021_2026.jsonl
cd ../state && for f in *.sqlite; do zstd -q -10 -f "$f" -o "$f.zst"; done && gh release upload tracker-state *.zst --clobber
```

The fingerprints file for each year is small (a few hundred MB), so keep
`fp*.sqlite` and the next year's comparison only needs the new download.

## What counts

- **Authors added or removed:** severity 3. **Title changed:** severity 3.
- **Abstract or reference list changed:** severity 2. **Author order changed:** severity 2.
- A change counts as announced (severity 0) when a correction, erratum or
  retraction for that paper appears in the tracker's notices on or after the
  older copy's filing date.

Candidates go through the same review issues as everything else. Nothing
reaches the site without the `approved` label.
