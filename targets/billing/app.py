"""Synthetic subscription billing target. Test fixture only.

Differs from the inventory fixture on purpose: a two-step wizard, radio buttons, a typed
correlation reference, an authenticated read API with a nested list envelope, and an
append-only event log instead of mutable rows.
"""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from fastapi import FastAPI, Header
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

HERE = Path(__file__).resolve().parent


class Order(BaseModel):
    account: str = Field(pattern="^AC-[0-9]{4}$")
    plan: str = Field(pattern="^(starter|team)$")
    po_reference: str = Field(pattern="^[A-Za-z0-9_-]{16,64}$")


def create_app(workspace: Path, fault: str = "", token: str = "local-read-token") -> FastAPI:
    database = workspace / "events.sqlite"

    def connect() -> sqlite3.Connection:
        return sqlite3.connect(database, timeout=5)

    with closing(connect()) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS events "
            "(seq INTEGER PRIMARY KEY AUTOINCREMENT, po_reference TEXT NOT NULL, body TEXT NOT NULL)"
        )

    app = FastAPI()

    @app.post("/v1/subscriptions")
    def subscribe(order: Order):
        if fault == "http500":
            return JSONResponse({"code": "payment_gateway"}, status_code=502)
        price = json.loads((workspace / "pricing.json").read_text())["monthly_cents"][order.plan]
        record = {**order.model_dump(), "monthly_cents": price, "status": "active"}
        with closing(connect()) as db, db:
            for _ in range(2 if fault == "double_write" else 1):
                if fault != "drop_write":
                    db.execute(
                        "INSERT INTO events(po_reference, body) VALUES (?,?)",
                        (order.po_reference, json.dumps(record)),
                    )
        return {"data": record}

    @app.get("/v1/subscriptions")
    def search(po_reference: str, authorization: str = Header(default="")):
        if authorization != f"Bearer {token}":
            return JSONResponse({"code": "unauthorized"}, status_code=401)
        with closing(connect()) as db:
            rows = db.execute(
                "SELECT body FROM events WHERE po_reference = ? ORDER BY seq", (po_reference,)
            ).fetchall()
        return {"data": [json.loads(r[0]) for r in rows]}

    @app.get("/")
    def index():
        return HTMLResponse((HERE / "static" / "index.html").read_text())

    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    return app


def factory() -> FastAPI:
    return create_app(
        Path(os.environ["APP_WORKSPACE"]),
        os.environ.get("APP_FAULT", ""),
        os.environ.get("BILLING_READ_TOKEN", "local-read-token"),
    )
