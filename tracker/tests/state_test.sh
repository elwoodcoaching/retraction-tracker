#!/usr/bin/env bash
# Checks state.sh against a pretend GitHub, including the cases that could have erased a database.
set -u; here=$(cd "$(dirname "$0")/.." && pwd); T=$(mktemp -d); export STATE_KEY=test PAUSE=0 REL=$T/rel; mkdir -p "$T/bin" "$REL"
cat > "$T/bin/gh" <<'G'
#!/usr/bin/env bash
[ "${GH_DOWN:-}" = 1 ] && { echo "HTTP 502: Bad Gateway" >&2; exit 1; }
case "$1 $2" in
 "release view") [ -f "$REL/.made" ] || { echo "release not found" >&2; exit 1; }
   python3 -c "import os,json,sys;d=sys.argv[1];print(json.dumps({'assets':[{'name':f,'size':os.path.getsize(d+'/'+f)} for f in sorted(os.listdir(d)) if f[0]!='.']}))" "$REL";;
 "release create") touch "$REL/.made";;
 "release download") [ "${GH_DL:-}" = fail ] && exit 1; cp "$REL"/*.enc "$5"/; [ "${GH_DL:-}" = half ] && rm "$(ls "$5"/*.enc | head -1)"; exit 0;;
 "release upload") shift 3; for f in "$@"; do [ "$f" = --clobber ] || cp "$f" "$REL"/; done;;
esac
G
chmod +x "$T/bin/gh"; export PATH="$T/bin:$PATH"; ok=0; bad=0
check() { if [ "$2" = "$3" ]; then ok=$((ok+1)); else bad=$((bad+1)); echo "FAIL $1 (wanted $3, got $2)"; fi; }
mk() { python3 -c "import sqlite3,sys,os;c=sqlite3.connect(sys.argv[1]);c.execute('create table t(x)');c.executemany('insert into t values(?)',[(os.urandom(500),) for _ in range(int(sys.argv[2]))]);c.commit()" "$1" "$2"; }
s() { bash "$here/state.sh" "$@" >/dev/null 2>&1; echo $?; }
sum() { cat "$REL"/*.enc | sha1sum; }
check "first run restore" "$(s restore r "$T/a")" 0; mk "$T/a/core.sqlite" 6000; mk "$T/a/text.sqlite" 50; check "first save" "$(s save r "$T/a")" 0
check "normal restore" "$(s restore r "$T/b")" 0; check "contents survive" "$(python3 -c "import sqlite3;print(sqlite3.connect('$T/b/core.sqlite').execute('select count(*) from t').fetchone()[0])")" 6000
check "normal save" "$(s save r "$T/b")" 0; was=$(sum)
check "GitHub down: restore stops" "$(GH_DOWN=1 s restore r "$T/c")" 1
check "download fails: restore stops" "$(GH_DL=fail s restore r "$T/d")" 1
check "half the files: restore stops" "$(GH_DL=half s restore r "$T/e")" 1
mkdir -p "$T/f"; mk "$T/f/core.sqlite" 3; check "never loaded: save refused" "$(s save r "$T/f")" 1
s restore r "$T/g" >/dev/null; rm "$T/g/core.sqlite"; mk "$T/g/core.sqlite" 3; check "shrunken: save refused" "$(s save r "$T/g")" 1
check "saved copy untouched" "$(sum)" "$was"
check "wrong key: restore stops" "$([ "$(STATE_KEY=other s restore r "$T/h")" != 0 ] && echo stops)" stops
rm -rf "$T"; echo "database safety: $ok passed, $bad failed"; [ "$bad" = 0 ]
