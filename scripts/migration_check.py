#!/usr/bin/env python3
"""Check the 1.1 quote-schema migration on a COPY of a 1.0 database. Never modifies the input.

    .venv/bin/python scripts/migration_check.py /path/to/copy-of-quotes.sqlite

Get a safe copy of the old Docker volume's database with `bash scripts/backup.sh` (1.3: it copies the
database together with any write-ahead log, recovers it on a private staged copy and writes one
verified 0600 file). A plain `cp` of quotes.sqlite alone can miss committed pages.
"""
import hashlib
import importlib.util
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def rows(path):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT id, customer, amount FROM quotes ORDER BY id").fetchall()


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main(source):
    source = Path(source)
    try:
        st = os.lstat(source)
    except OSError:
        raise SystemExit(f"FAIL: not a file: {source}") from None
    if not stat.S_ISREG(st.st_mode):  # also refuses a link: the input is never followed
        raise SystemExit(f"FAIL: {source} is not a regular file (links and special files are refused)")
    source_digest = sha(source)
    with tempfile.TemporaryDirectory() as tmp:  # mode 0700, removed on exit: the disposable copy
        work = Path(tmp) / "quotes.sqlite"
        shutil.copyfile(source, work)
        work.chmod(0o600)
        try:
            before = rows(work)
        except sqlite3.DatabaseError as exc:
            raise SystemExit(f"FAIL: the backup cannot be read as the 1.0 quotes table ({exc}); do NOT start the new stack") from None
        os.environ["QUOTE_DB"] = str(work)
        spec = importlib.util.spec_from_file_location("target_backend", ROOT / "target-app/backend/app.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from fastapi.testclient import TestClient

        for round_ in (1, 2):  # the second start must be a no-op
            with TestClient(module.app) as client:
                assert client.get("/api/health").json() == {"ready": True}
                for quote_id, customer, amount in before[:3]:
                    got = client.get(f"/api/quotes/{quote_id}").json()
                    assert got == {"id": quote_id, "customer": customer, "amount": amount, "currency": "INR"}, got
                key = "rp_migration_check_0001"
                a = client.post("/api/quotes", json={"customer": "member"}, headers={"Idempotency-Key": key}).json()
                b = client.post("/api/quotes", json={"customer": "member"}, headers={"Idempotency-Key": key}).json()
                assert a == b, "idempotent replay failed"
        with sqlite3.connect(work) as raw:
            cols = [r[1] for r in raw.execute("PRAGMA table_info(quotes)")]
            assert cols == ["id", "customer", "amount"], f"quotes table was altered: {cols}"
            raw.execute("INSERT INTO quotes VALUES (?,?,?)", ("f" * 32, "standard", 100))  # a 1.0-style write
            raw.execute("DELETE FROM quotes WHERE id=?", ("f" * 32,))
        after = rows(work)
        assert [r for r in after if r in before] == before, "an existing row changed"
        assert len(after) == len(before) + 1, "expected exactly one new quote for the reused key"
    assert sha(source) == source_digest, "input file was modified"  # sanity: we only touched the copy
    print(f"OK: {len(before)} existing rows preserved and readable; migration ran twice; quotes table unchanged and still accepts 1.0-style inserts (rollback-safe); one keyed quote created once; input untouched.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    main(sys.argv[1])
