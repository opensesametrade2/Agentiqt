#!/usr/bin/env bash
set -euo pipefail
umask 077
dest=${1:?Usage: bash scripts/backup_db.sh /secure/path/backup.sqlite3}
test ! -e "$dest" || { echo "Refusing to overwrite backup" >&2; exit 1; }
tmp=$(mktemp); trap 'rm -f "$tmp"' EXIT
docker compose exec -T agentiqt python -c 'import os,sqlite3,tempfile,sys,pathlib
source=os.environ.get("DB_FILE","/data/agentiqt.sqlite3")
with tempfile.NamedTemporaryFile() as f:
 with sqlite3.connect("file:"+source+"?mode=ro",uri=True) as src, sqlite3.connect(f.name) as dst:
  src.backup(dst)
  assert dst.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
 sys.stdout.buffer.write(pathlib.Path(f.name).read_bytes())' > "$tmp"
python - "$tmp" <<'PY'
import sqlite3,sys
with sqlite3.connect("file:"+sys.argv[1]+"?mode=ro",uri=True) as c:
 assert c.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
PY
# Exclusive creation prevents accidental overwrite; backup contains sensitive broker metadata.
(set -o noclobber; cat "$tmp" > "$dest")
echo "Backup validated: $dest"
