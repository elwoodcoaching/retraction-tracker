#!/usr/bin/env bash
# Loads and saves a tracker database kept (encrypted) in a GitHub release. One copy of this logic, used by every workflow.
#   bash tracker/state.sh restore tracker-state state
#   bash tracker/state.sh save    tracker-state state "Integrity tracker state"
# Two rules: (1) if there is any doubt about whether a saved database exists or arrived whole, stop: starting from empty
# and then saving would erase it. (2) never save a file much smaller than the one it replaces.
set -euo pipefail
cmd=$1; rel=$2; dir=$3; title=${4:-$rel}
mkdir -p "$dir"

exists() {   # yes / no; anything unclear stops the run
  for i in 1 2 3 4; do
    if gh release view "$rel" --json assets >"$dir/.assets.json" 2>"$dir/.err"; then echo yes; return; fi
    if grep -qi "not found" "$dir/.err"; then echo no; return; fi
    sleep "${PAUSE:-20}"
  done
  cat "$dir/.err" >&2
  echo "::error::Couldn't tell whether a saved database exists, so stopping." >&2
  exit 1
}

have=$(exists)
if [ "$cmd" = restore ]; then
  if [ "$have" = no ]; then echo "First run: starting with an empty database."; exit 0; fi
  want=$(python3 -c "import json,sys;print(sum(a['name'].endswith('.enc') for a in json.load(open(sys.argv[1]))['assets']))" "$dir/.assets.json")
  if [ "$want" = 0 ]; then echo "Nothing saved yet."; exit 0; fi
  for i in 1 2 3; do gh release download "$rel" --dir "$dir" --pattern '*.enc' --clobber && break; [ "$i" = 3 ] && { echo "::error::The saved database could not be downloaded. Stopping, so that it is not replaced."; exit 1; }; sleep "${PAUSE:-20}"; done
  got=$(ls "$dir"/*.enc | wc -l)
  [ "$got" = "$want" ] || { echo "::error::Only $got of $want database files arrived. Stopping."; exit 1; }
  for f in "$dir"/*.enc; do
    openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:STATE_KEY -in "$f" -out "${f%.enc}"
    rm "$f"; zstd -d -q -f --rm "${f%.enc}"
  done
  for f in "$dir"/*.sqlite; do
    python3 -c "import sqlite3,sys;c=sqlite3.connect(sys.argv[1]);n=c.execute('SELECT COUNT(*) FROM sqlite_master').fetchone()[0];sys.exit(0 if n else 1)" "$f" \
      || { echo "::error::$f arrived damaged. Stopping."; exit 1; }
  done
  ls "$dir"/*.sqlite | xargs -n1 basename | sort >"$dir/.restored"
  ls -la "$dir"; exit 0
fi

ls "$dir"/*.sqlite >/dev/null 2>&1 || { echo "No database yet, nothing to save."; exit 0; }
if [ "$have" = yes ] && [ ! -f "$dir/.restored" ] && grep -q '\.enc"' "$dir/.assets.json"; then
  echo "::error::A saved database exists but was never loaded in this run. Not saving over it."; exit 1
fi
bad=0
for f in "$dir"/*.sqlite; do
  python3 -c "import sqlite3,sys;c=sqlite3.connect(sys.argv[1]);c.execute('PRAGMA wal_checkpoint(TRUNCATE)');c.execute('SELECT COUNT(*) FROM sqlite_master').fetchone()" "$f"
  zstd -q -T0 -"${LEVEL:-3}" -f "$f" -o "$f.zst"
  openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass env:STATE_KEY -in "$f.zst" -out "$f.zst.enc"
  rm -f "$f.zst"
  old=$(python3 -c "import json,sys;print(next((a['size'] for a in json.load(open(sys.argv[1])).get('assets',[]) if a['name']==sys.argv[2]),0))" "$dir/.assets.json" "$(basename "$f").zst.enc" 2>/dev/null || echo 0)
  new=$(stat -c %s "$f.zst.enc")
  if [ "$old" -gt 1000000 ] && [ "$new" -lt $((old * 6 / 10)) ]; then
    echo "::error::$(basename "$f") would shrink from $old to $new bytes. Keeping the saved copy."; bad=1; rm "$f.zst.enc"
  fi
done
[ "$bad" = 0 ] || { rm -f "$dir"/*.enc; exit 1; }
[ "$have" = yes ] || gh release create "$rel" --title "$title" --notes "Encrypted working database. Updated by the workflow." --latest=false
for i in 1 2 3; do gh release upload "$rel" "$dir"/*.sqlite.zst.enc --clobber && break; [ "$i" = 3 ] && exit 1; sleep "${PAUSE:-30}"; done
rm -f "$dir"/*.enc
echo "Saved: $(ls "$dir"/*.sqlite | xargs -n1 basename | tr '\n' ' ')"
gh release view "$rel" --json assets >"$dir/.assets.json" 2>/dev/null || true
ls "$dir"/*.sqlite | xargs -n1 basename | sort >"$dir/.restored"
