import importlib.util
import sqlite3
from fastapi.testclient import TestClient
from releasepilot.core import ROOT


def load_app(db_path):
    """Import the real target backend bound to a SQLite file."""
    import os

    os.environ["QUOTE_DB"] = str(db_path)
    spec = importlib.util.spec_from_file_location(
        "quote_target_" + str(abs(hash(str(db_path)))), ROOT / "target-app/backend/app.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def count_quotes(db_path):
    with sqlite3.connect(db_path) as db:
        return db.execute("SELECT COUNT(*) FROM quotes").fetchone()[0]


class AppBackend:
    """Backend adapter for replay.Session that talks to the real FastAPI app + SQLite."""

    def __init__(self, client):
        self.c = client
        self.lookups_fail = False

    def post(self, customer, key):
        r = self.c.post("/api/quotes", json={"customer": customer}, headers={"Idempotency-Key": key})
        return r.status_code, (r.json() if r.status_code == 200 else {})

    def by_key(self, key):
        if self.lookups_fail:
            raise ConnectionError("lookup unavailable")
        r = self.c.get("/api/requests/" + key)
        return r.json()["quote"] if r.status_code == 200 else None

    def by_id(self, quote_id):
        return self.c.get("/api/quotes/" + quote_id).json()

    def estimate(self, customer):
        r = self.c.get("/api/estimate", params={"customer": customer})
        return r.status_code, r.json()
