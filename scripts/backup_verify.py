#!/usr/bin/env python3
"""Verify a copied quotes database on the host. Read-only; writes only a SHA-256 sidecar.

    .venv/bin/python scripts/backup_verify.py PATH [--expect-rows N]

Checks: the file exists and is non-empty, starts with the SQLite header, opens read-only,
passes PRAGMA integrity_check, has a `quotes` table with the 1.0 columns, and counts its rows.
Prints the row count and SHA-256 and writes PATH.sha256 (`sha256sum -c` compatible).

1.3: the target must be a regular file that is not a link, and it is never opened for writing. The
sidecar is created exclusively with mode 0600; an existing sidecar is accepted only if it already
holds the same digest, never overwritten. Every failure is a SystemExit with the failed check.
"""
import argparse
import hashlib
import os
import sqlite3
import stat
import sys
from pathlib import Path

COLUMNS = ["id", "customer", "amount"]


def _digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _write_sidecar(path, digest):
    side = Path(str(path) + ".sha256")
    line = f"{digest}  {path.name}\n"
    try:
        fd = os.open(side, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        if side.is_symlink() or side.read_text() != line:
            raise SystemExit(f"FAIL: {side} already exists with different content; refusing to overwrite it") from None
        return
    with os.fdopen(fd, "w") as f:
        f.write(line)


def verify(path, expect_rows=None, expect_sha256=None):
    """Return {'rows', 'sha256', 'bytes', 'tables'} or raise SystemExit with the failed check."""
    path = Path(path)
    try:
        st = os.lstat(path)
    except OSError:
        raise SystemExit(f"FAIL: {path} is missing or unreadable") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise SystemExit(f"FAIL: {path} is not a regular file (links and special files are refused)")
    if st.st_size == 0:
        raise SystemExit(f"FAIL: {path} is missing or empty")
    try:
        with open(path, "rb") as f:
            header = f.read(16)
    except OSError as exc:
        raise SystemExit(f"FAIL: cannot read {path}: {exc.strerror}. If it is owned by root, the copy helper left it unreadable") from None
    if header != b"SQLite format 3\x00":
        raise SystemExit(f"FAIL: {path} does not start with the SQLite header")
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        try:
            result = db.execute("PRAGMA integrity_check").fetchall()
        except sqlite3.DatabaseError as exc:
            raise SystemExit(f"FAIL: SQLite cannot read {path}: {exc}") from None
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
    digest = _digest(path)
    if expect_sha256 is not None and digest != expect_sha256:
        raise SystemExit(f"FAIL: sha256 {digest[:16]}... differs from the expected {expect_sha256[:16]}...")
    _write_sidecar(path, digest)
    return {"rows": rows, "sha256": digest, "bytes": st.st_size, "tables": tables}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("path")
    ap.add_argument("--expect-rows", type=int)
    ap.add_argument("--expect-sha256")
    a = ap.parse_args()
    out = verify(a.path, a.expect_rows, a.expect_sha256)
    print(f"ok backup {a.path}: {out['rows']} quote rows, {out['bytes']} bytes, sha256 {out['sha256'][:16]}..., tables {out['tables']}")
    sys.exit(0)
