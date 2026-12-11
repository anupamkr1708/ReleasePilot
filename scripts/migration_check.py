#!/usr/bin/env python3
"""Check the 1.1 quote-schema migration on a COPY of a 1.0 database. Never modifies the input.

    .venv/bin/python scripts/migration_check.py /path/to/copy-of-quotes.sqlite

Get a copy of the old Docker volume's database without touching it:
    docker run --rm -v releasepilot_quotes:/data:ro -v "$PWD":/out alpine cp /data/quotes.sqlite /out/quotes-copy.sqlite
"""
import importlib.util
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def rows(path):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT id, customer, amount FROM quotes ORDER BY id").fetchall()


def main(source):
    source = Path(source)
    if not source.is_file():
        raise SystemExit(f"not a file: {source}")
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "quotes.sqlite"
        shutil.copy2(source, work)
        before = rows(work)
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
    assert rows(source) == before, "input file was modified"  # sanity: we only touched the copy
    print(f"OK: {len(before)} existing rows preserved and readable; migration ran twice; quotes table unchanged and still accepts 1.0-style inserts (rollback-safe); one keyed quote created once; input untouched.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    main(sys.argv[1])
