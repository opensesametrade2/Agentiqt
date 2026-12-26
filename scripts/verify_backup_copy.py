#!/usr/bin/env python3
"""Read-only integrity check of an offline SQLite backup; never restores into production."""
import pathlib,sqlite3,sys
if len(sys.argv)!=2:raise SystemExit("Usage: python scripts/verify_backup_copy.py /secure/offline-backup.sqlite3")
p=pathlib.Path(sys.argv[1]).resolve(strict=True)
with sqlite3.connect(p.as_uri()+"?mode=ro",uri=True,timeout=5) as db:
    db.execute("PRAGMA query_only=ON")
    result=db.execute("PRAGMA integrity_check").fetchall()
    if result!=[("ok",)]:raise SystemExit("Backup integrity check failed")
    print("Backup integrity OK; schema revision",db.execute("PRAGMA user_version").fetchone()[0])
print("An isolated restore drill and broker lifecycle reconciliation are still required.")
