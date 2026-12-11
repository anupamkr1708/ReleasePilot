#!/usr/bin/env python3
"""Verify a copied quotes database on the host. Read-only; writes only a SHA-256 sidecar.

    .venv/bin/python scripts/backup_verify.py PATH [--expect-rows N]

Checks: the file exists and is non-empty, starts with the SQLite header, opens read-only,
passes PRAGMA integrity_check, has a `quotes` table with the 1.0 columns, and counts its rows.
Prints the row count and SHA-256 and writes PATH.sha256 (`sha256sum -c` compatible).
"""
import argparse
import hashlib
import sqlite3
import sys
from pathlib import Path

COLUMNS = ["id", "customer", "amount"]


def verify(path, expect_rows=None):
    """Return {'rows', 'sha256', 'bytes', 'tables'} or raise SystemExit with the failed check."""
    path = Path(path)
    if not path.is_file() or path.stat().st_size == 0:
        raise SystemExit(f"FAIL: {path} is missing or empty")
    if path.read_bytes()[:16] != b"SQLite format 3\x00":
        raise SystemExit(f"FAIL: {path} does not start with the SQLite header")
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        result = db.execute("PRAGMA integrity_check").fetchall()
        if result != [("ok",)]:
            raise SystemExit(f"FAIL: integrity_check reported {result[:3]}")
        tables = sorted(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'"))
        if "quotes" not in tables:
            raise SystemExit(f"FAIL: no quotes table (tables: {tables})")
        cols = [r[1] for r in db.execute("PRAGMA table_info(quotes)")]
        if cols[:3] != COLUMNS:
            raise SystemExit(f"FAIL: quotes columns are {cols}, expected to start with {COLUMNS}")
        rows = db.execute("SELECT COUNT(*) FROM quotes").fetchone()[0]
    finally:
        db.close()
    if expect_rows is not None and rows != expect_rows:
        raise SystemExit(f"FAIL: {rows} rows, expected {expect_rows}")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    Path(str(path) + ".sha256").write_text(f"{digest}  {path.name}\n")
    return {"rows": rows, "sha256": digest, "bytes": path.stat().st_size, "tables": tables}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("path")
    ap.add_argument("--expect-rows", type=int)
    a = ap.parse_args()
    out = verify(a.path, a.expect_rows)
    print(f"ok backup {a.path}: {out['rows']} quote rows, {out['bytes']} bytes, sha256 {out['sha256'][:16]}..., tables {out['tables']}")
    sys.exit(0)
