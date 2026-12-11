"""Quote contract v2. Monetary amounts are whole INR.

Quotes are persisted. A caller may send an opaque Idempotency-Key so that a
retried submission resolves to the same quote instead of creating a second one.
Uniqueness is enforced by SQLite inside a write transaction, not by process
memory. Previews are read-only and never create a row.
"""
import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import asynccontextmanager, closing
from typing import Literal
from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel

DB = os.getenv("QUOTE_DB", "/data/quotes.sqlite")
KEY = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
PRICES = {"standard": 100, "member": 90}


def connect():
    # Autocommit mode: every transaction below is an explicit BEGIN IMMEDIATE.
    db = sqlite3.connect(DB, timeout=5, isolation_level=None)
    db.execute("PRAGMA busy_timeout=5000")
    return db


def migrate(db):
    """Create or upgrade the schema in place. Safe to run any number of times.

    The 1.0 `quotes` table is not altered, so existing rows, ids and the 1.0 code's
    positional INSERT keep working, including after a rollback to 1.0. Idempotency
    state lives in a separate table that 1.0 code never reads or writes.
    """
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute(
            "CREATE TABLE IF NOT EXISTS quotes (id TEXT PRIMARY KEY, customer TEXT NOT NULL, amount INTEGER NOT NULL)"
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS quote_requests (
                 idem_key TEXT PRIMARY KEY,
                 quote_id TEXT NOT NULL REFERENCES quotes(id),
                 request_hash TEXT NOT NULL,
                 presentations INTEGER NOT NULL DEFAULT 1)"""
        )
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


@asynccontextmanager
async def lifespan(app):
    with closing(connect()) as db:
        migrate(db)
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)


class Request(BaseModel):
    customer: Literal["standard", "member"]


def request_hash(request):
    """Fingerprint of the material request data bound to an idempotency key."""
    body = json.dumps({"customer": request.customer}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def body_of(row):
    return {
        "id": row[0],
        "customer": row[1],
        "amount": row[2],
        "currency": "INR",
    }


def checked_key(value):
    if value is None:
        return None
    if not KEY.fullmatch(value):
        raise HTTPException(400, "invalid_idempotency_key")
    return value


@app.get("/api/health")
def health():
    with closing(connect()) as db:
        db.execute("SELECT id FROM quotes LIMIT 1").fetchone()
    return {"ready": True}


@app.get("/api/estimate")
def estimate(customer: Literal["standard", "member"]):
    """Read-only price preview. Writes nothing and returns no quote id."""
    return {
        "customer": customer,
        "amount": PRICES[customer],
        "currency": "INR",
        "preview": True,
    }


@app.post("/api/quotes", status_code=200)
def create(
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None),
):
    key = checked_key(idempotency_key)
    fingerprint = request_hash(request)
    amount = PRICES[request.customer]
    with closing(connect()) as db:
        db.execute("BEGIN IMMEDIATE")  # serializes concurrent presentations of a key
        try:
            if key is not None:
                row = db.execute(
                    "SELECT q.id,q.customer,q.amount,r.request_hash FROM quote_requests r "
                    "JOIN quotes q ON q.id=r.quote_id WHERE r.idem_key=?",
                    (key,),
                ).fetchone()
                if row is not None:
                    if row[3] != fingerprint:
                        db.execute("ROLLBACK")
                        # Nothing about the stored quote is disclosed.
                        raise HTTPException(409, "idempotency_key_conflict")
                    db.execute(
                        "UPDATE quote_requests SET presentations=presentations+1 WHERE idem_key=?",
                        (key,),
                    )
                    db.execute("COMMIT")
                    response.headers["Idempotent-Replayed"] = "true"
                    return body_of(row)
            quote_id = uuid.uuid4().hex
            # Same statement shape as 1.0, so the quotes table stays 1.0-compatible.
            db.execute(
                "INSERT INTO quotes VALUES (?,?,?)", (quote_id, request.customer, amount)
            )
            if key is not None:
                db.execute(
                    "INSERT INTO quote_requests(idem_key,quote_id,request_hash) VALUES (?,?,?)",
                    (key, quote_id, fingerprint),
                )
            db.execute("COMMIT")
        except HTTPException:
            raise
        except BaseException:
            try:
                db.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    print(json.dumps({"event": "quote_created", "id": quote_id}), flush=True)
    return body_of((quote_id, request.customer, amount))


@app.get("/api/quotes/{quote_id}")
def read(quote_id: str):
    with closing(connect()) as db:
        row = db.execute(
            "SELECT id,customer,amount FROM quotes WHERE id=?", (quote_id,)
        ).fetchone()
    if row is None:
        raise HTTPException(404)
    return dict(zip(("id", "customer", "amount"), row), currency="INR")


@app.get("/api/requests/{key}")
def read_request(key: str):
    """Read-only reconciliation: which quote, if any, did this request key create."""
    checked_key(key)
    with closing(connect()) as db:
        row = db.execute(
            "SELECT q.id,q.customer,q.amount,r.presentations FROM quote_requests r "
            "JOIN quotes q ON q.id=r.quote_id WHERE r.idem_key=?",
            (key,),
        ).fetchone()
    if row is None:
        # A distinct body lets a client tell "no such request" from "no such endpoint".
        raise HTTPException(404, "request_not_found")
    return {"quote": body_of(row), "presentations": row[3]}
