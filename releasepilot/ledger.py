"""Single-use decisions. No database transaction spans an engine call."""
import json
import sqlite3
import time
from contextlib import contextmanager
from .core import L, home, now, run_id


@contextmanager
def transaction():
    db = sqlite3.connect(home() / "approvals.sqlite", timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute(
            "CREATE TABLE IF NOT EXISTS actions (run TEXT PRIMARY KEY, proposal TEXT NOT NULL, expires REAL NOT NULL, decision TEXT, phase TEXT NOT NULL DEFAULT 'pending', result TEXT)"
        )
        db.execute("BEGIN IMMEDIATE")
        have = {r[1] for r in db.execute("PRAGMA table_info(actions)")}
        if "decided_at" not in have:
            db.execute("ALTER TABLE actions ADD COLUMN decided_at TEXT")
        if "dispatches" not in have:
            # Claims granted for execution since 1.1. Rows from 1.0 start at 0.
            db.execute("ALTER TABLE actions ADD COLUMN dispatches INTEGER NOT NULL DEFAULT 0")
        yield db
        db.commit()
    finally:
        db.close()


def propose(run, proposal):
    if proposal.get("run") != run:
        raise ValueError("Proposal belongs to a different run")
    encoded = json.dumps(proposal, sort_keys=True)
    with transaction() as db:
        db.execute(
            "INSERT OR IGNORE INTO actions(run,proposal,expires) VALUES(?,?,?)",
            (run_id(run), encoded, time.time() + L["approval_seconds"]),
        )
        if (
            db.execute("SELECT proposal FROM actions WHERE run=?", (run,)).fetchone()[0]
            != encoded
        ):
            raise ValueError("Proposal differs from persisted intent")


def row(db, run):
    r = db.execute("SELECT * FROM actions WHERE run=?", (run_id(run),)).fetchone()
    if r is None:
        raise ValueError("No action for this run")
    return dict(r)


def get(run):
    with transaction() as db:
        r = row(db, run)
    r["proposal"] = json.loads(r["proposal"])
    return r


def decide(run, decision):
    if decision not in ("approved", "rejected"):
        raise ValueError("Invalid decision")
    with transaction() as db:
        r = row(db, run)
        if r["decision"] and r["decision"] != decision:
            raise ValueError("A different decision is already recorded")
        db.execute(
            "UPDATE actions SET decision=?,decided_at=COALESCE(decided_at,?) WHERE run=?",
            (decision, now(), run),
        )


def claim(run, proposal):
    with transaction() as db:
        r = row(db, run)
        if r["decision"] != "approved" or json.loads(r["proposal"]) != proposal:
            raise ValueError("Intent does not authorize this target and action")
        if r["phase"] == "done":
            return "done"
        if r["phase"] == "claimed":
            return "reconcile"
        if time.time() > r["expires"]:
            raise ValueError("Approval expired")
        db.execute(
            "UPDATE actions SET phase='claimed',dispatches=dispatches+1 WHERE run=?", (run,)
        )
        return "execute"


def finish(run, result):
    with transaction() as db:
        db.execute(
            "UPDATE actions SET phase='done',result=? WHERE run=? AND phase='claimed'",
            (result, run),
        )
    return result


def peek(run):
    """Read-only view of a run's action row for eligibility checks. Never creates or migrates anything.

    Returns None when there is no ledger file or no row. `dispatches` is None for a pre-1.1 ledger
    that lacks the column, so callers can tell "unknown" from zero.
    """
    path = home() / "approvals.sqlite"
    if not path.is_file():
        return None
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        have = {r[1] for r in db.execute("PRAGMA table_info(actions)")}
        if not have:
            return None
        r = db.execute("SELECT * FROM actions WHERE run=?", (run_id(run),)).fetchone()
    finally:
        db.close()
    if r is None:
        return None
    out = dict(r)
    out.setdefault("dispatches", None)
    out.setdefault("decided_at", None)
    out["proposal"] = json.loads(out["proposal"])
    return out
