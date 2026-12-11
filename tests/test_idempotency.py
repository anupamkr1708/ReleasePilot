"""P0-B at the server boundary: real FastAPI, real SQLite, real threads."""
import sqlite3
import threading
import pytest
from fastapi.testclient import TestClient
from .helpers import count_quotes, load_app

KEY = "rp_" + "k" * 20


def post(client, customer="member", key=KEY):
    headers = {"Idempotency-Key": key} if key else {}
    return client.post("/api/quotes", json={"customer": customer}, headers=headers)


@pytest.fixture
def client(tmp_path):
    db = tmp_path / "q.sqlite"
    with TestClient(load_app(db).app) as c:
        c.db = db
        yield c


def test_same_key_same_request_returns_same_quote(client):
    a, b = post(client), post(client)
    assert a.status_code == b.status_code == 200 and a.json() == b.json()
    assert b.headers["idempotent-replayed"] == "true" and "idempotent-replayed" not in a.headers
    assert count_quotes(client.db) == 1
    assert client.get("/api/requests/" + KEY).json()["presentations"] == 2


def test_concurrent_requests_with_one_key_create_one_quote(client):
    results = []
    threads = [threading.Thread(target=lambda: results.append(post(client))) for _ in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert {r.status_code for r in results} == {200}
    assert len({r.json()["id"] for r in results}) == 1
    assert count_quotes(client.db) == 1


def test_key_reuse_with_different_data_conflicts_without_disclosure(client):
    first = post(client, "member").json()
    r = post(client, "standard")
    assert r.status_code == 409
    assert first["id"] not in r.text and "member" not in r.text and "90" not in r.text
    assert count_quotes(client.db) == 1
    # The original request is unaffected.
    assert client.get("/api/requests/" + KEY).json()["quote"] == first


def test_distinct_requests_create_distinct_quotes(client):
    a = post(client, "member", "rp_" + "a" * 20).json()
    b = post(client, "member", "rp_" + "b" * 20).json()
    c = post(client, "member", key=None).json()
    d = post(client, "member", key=None).json()  # no key: 1.0 behavior, no dedupe
    assert len({a["id"], b["id"], c["id"], d["id"]}) == 4 and count_quotes(client.db) == 4


def test_invalid_key_rejected_and_unknown_key_distinguishable(client):
    assert post(client, key="short").status_code == 400
    assert client.get("/api/requests/short").status_code == 400
    r = client.get("/api/requests/rp_" + "z" * 20)
    assert r.status_code == 404 and r.json()["detail"] == "request_not_found"
    assert client.get("/api/nothing-here").json()["detail"] == "Not Found"


def test_preview_is_read_only(client):
    r = client.get("/api/estimate", params={"customer": "member"})
    assert r.json() == {"customer": "member", "amount": 90, "currency": "INR", "preview": True}
    assert "id" not in r.json() and count_quotes(client.db) == 0
    assert client.get("/api/estimate", params={"customer": "other"}).status_code == 422


def legacy_db(path):
    """A database exactly as 1.0 created it, with rows."""
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE quotes (id TEXT PRIMARY KEY, customer TEXT NOT NULL, amount INTEGER NOT NULL)")
        db.executemany("INSERT INTO quotes VALUES (?,?,?)", [("a" * 32, "member", 90), ("b" * 32, "standard", 100)])


def test_migrating_a_1_0_database_twice_preserves_rows_and_the_1_0_table(tmp_path):
    db = tmp_path / "old.sqlite"
    legacy_db(db)
    for _ in range(2):  # second start is a no-op migration
        with TestClient(load_app(db).app) as c:
            assert c.get("/api/health").json() == {"ready": True}
            assert c.get("/api/quotes/" + "a" * 32).json() == {
                "id": "a" * 32, "customer": "member", "amount": 90, "currency": "INR"}
            assert c.get("/api/quotes/" + "b" * 32).json()["amount"] == 100
    with sqlite3.connect(db) as raw:
        cols = [r[1] for r in raw.execute("PRAGMA table_info(quotes)")]
        tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert cols == ["id", "customer", "amount"]  # the 1.0 table is untouched
    assert tables == {"quotes", "quote_requests"}
    # The upgraded schema is usable, and old rows are never part of any key.
    with TestClient(load_app(db).app) as c:
        new = post(c).json()
        assert post(c).json() == new and count_quotes(db) == 3


def test_a_migrated_database_still_accepts_1_0_style_writes_so_rollback_is_safe(tmp_path):
    db = tmp_path / "old.sqlite"
    legacy_db(db)
    with TestClient(load_app(db).app) as c:
        post(c)
    with sqlite3.connect(db) as raw:  # exactly what the 1.0 backend executes
        raw.execute("INSERT INTO quotes VALUES (?,?,?)", ("c" * 32, "standard", 100))
        assert raw.execute("SELECT amount FROM quotes WHERE id=?", ("c" * 32,)).fetchone() == (100,)
    with TestClient(load_app(db).app) as c:
        assert c.get("/api/quotes/" + "c" * 32).json()["amount"] == 100


def test_fresh_database_gets_the_current_schema(tmp_path):
    with TestClient(load_app(tmp_path / "fresh.sqlite").app) as c:
        assert post(c).status_code == 200
    with sqlite3.connect(tmp_path / "fresh.sqlite") as raw:
        sql = raw.execute("SELECT sql FROM sqlite_master WHERE name='quote_requests'").fetchone()[0]
    assert "PRIMARY KEY" in sql.upper() and "idem_key" in sql


def test_primary_key_is_the_backstop(tmp_path):
    """Even a writer that bypasses the endpoint cannot bind two quotes to one key."""
    db = tmp_path / "q.sqlite"
    with TestClient(load_app(db).app) as c:
        post(c)
    with sqlite3.connect(db) as raw:
        raw.execute("INSERT INTO quotes VALUES (?,?,?)", ("c" * 32, "member", 90))
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute("INSERT INTO quote_requests(idem_key,quote_id,request_hash) VALUES (?,?,?)", (KEY, "c" * 32, "x"))
