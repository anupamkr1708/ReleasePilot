"""One SQLite database holds runs, the operation state machine and verifications.

There is a single source of truth, so there is no checkpoint/ledger split to reconcile:
reports on disk are exports and can always be rebuilt. Every state change is a
compare-and-set on the previous state inside an immediate transaction.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .errors import Refused
from .evidence import now

SCHEMA = 1
TRANSITIONS: dict[str, frozenset[str]] = {
    "proposed": frozenset({"approved", "rejected", "expired", "invalidated"}),
    "approved": frozenset({"claimed", "rejected", "expired", "invalidated"}),
    "claimed": frozenset({"succeeded", "not_executed", "unconfirmed"}),
    "rejected": frozenset(),
    "expired": frozenset(),
    "invalidated": frozenset(),
    "succeeded": frozenset(),
    "not_executed": frozenset(),
    "unconfirmed": frozenset(),
}
DDL = """
CREATE TABLE runs (run_id TEXT PRIMARY KEY, target_id TEXT NOT NULL, scenario_id TEXT NOT NULL,
  profile_path TEXT NOT NULL, created REAL NOT NULL, record TEXT NOT NULL);
CREATE TABLE operations (run_id TEXT PRIMARY KEY REFERENCES runs(run_id),
  approval_id TEXT NOT NULL UNIQUE, digest TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL,
  expires REAL NOT NULL, decided_at TEXT, decided_by TEXT, receipt TEXT);
CREATE TABLE transitions (seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL, from_state TEXT,
  to_state TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE verifications (seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL, body TEXT NOT NULL);
"""


class Store:
    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory = directory
        self.path = directory / "engine.sqlite"
        with self.transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                    raise Refused("unknown_database", "unversioned tables already exist")
                for statement in DDL.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute(f"PRAGMA user_version = {SCHEMA}")
            elif version != SCHEMA:
                raise Refused("unsupported_state_version", f"database is version {version}")
        self.path.chmod(0o600)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    def create_run(
        self, record: dict[str, Any], profile_path: Path, operation: dict[str, Any] | None
    ) -> None:
        """The run and its proposal appear together or not at all."""
        with self.transaction() as db:
            db.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?)",
                (
                    record["run_id"],
                    record["target"]["id"],
                    record["scenario"]["id"],
                    str(profile_path),
                    time.time(),
                    json.dumps(record),
                ),
            )
            if operation:
                db.execute(
                    "INSERT INTO operations(run_id, approval_id, digest, body, state, expires) "
                    "VALUES (?,?,?,?, 'proposed', ?)",
                    (
                        record["run_id"],
                        operation["body"]["approval_id"],
                        operation["digest"],
                        json.dumps(operation["body"], sort_keys=True),
                        operation["body"]["expires_at"],
                    ),
                )
                self._log(db, record["run_id"], None, "proposed")

    @staticmethod
    def _log(db: sqlite3.Connection, run_id: str, before: str | None, after: str) -> None:
        db.execute(
            "INSERT INTO transitions(run_id, from_state, to_state, at) VALUES (?,?,?,?)",
            (run_id, before, after, now()),
        )

    def run(self, run_id: str) -> dict[str, Any]:
        with self.transaction() as db:
            row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise Refused("unknown_run", "no such run")
        return {**dict(row), "record": json.loads(row["record"])}

    def operation(self, run_id: str) -> dict[str, Any] | None:
        with self.transaction() as db:
            row = db.execute("SELECT * FROM operations WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            return None
        out = {**dict(row), "body": json.loads(row["body"])}
        out["receipt"] = json.loads(row["receipt"]) if row["receipt"] else None
        return out

    def transition(
        self,
        run_id: str,
        expected: str,
        new: str,
        *,
        unexpired: bool = False,
        decided_by: str | None = None,
        receipt: dict[str, Any] | None = None,
    ) -> None:
        if new not in TRANSITIONS.get(expected, frozenset()):
            raise Refused("invalid_transition", f"{expected} -> {new} is not a transition")
        sets, values = ["state=?"], [new]
        if decided_by is not None:
            sets += ["decided_at=?", "decided_by=?"]
            values += [now(), decided_by]
        if receipt is not None:
            sets.append("receipt=?")
            values.append(json.dumps(receipt))
        where, args = "run_id=? AND state=?", [run_id, expected]
        if unexpired:
            where += " AND expires > ?"
            args.append(time.time())  # type: ignore[arg-type]
        with self.transaction() as db:
            changed = db.execute(
                f"UPDATE operations SET {', '.join(sets)} WHERE {where}", (*values, *args)
            ).rowcount
            if changed != 1:
                raise Refused("state_conflict", f"the operation is no longer {expected}, or expired")
            self._log(db, run_id, expected, new)

    def history(self, run_id: str) -> list[dict[str, Any]]:
        with self.transaction() as db:
            rows = db.execute(
                "SELECT from_state, to_state, at FROM transitions WHERE run_id=? ORDER BY seq",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def add_verification(self, run_id: str, body: dict[str, Any]) -> None:
        with self.transaction() as db:
            db.execute("INSERT INTO verifications(run_id, body) VALUES (?,?)", (run_id, json.dumps(body)))

    def verifications(self, run_id: str) -> list[dict[str, Any]]:
        with self.transaction() as db:
            rows = db.execute(
                "SELECT body FROM verifications WHERE run_id=? ORDER BY seq", (run_id,)
            ).fetchall()
        return [json.loads(r["body"]) for r in rows]

    def purge(self, older_than_days: float) -> list[str]:
        """Delete old runs, never one that is approved or mid-execution."""
        cutoff = time.time() - older_than_days * 86_400
        with self.transaction() as db:
            ids = [
                r["run_id"]
                for r in db.execute(
                    "SELECT r.run_id FROM runs r LEFT JOIN operations o USING (run_id) "
                    "WHERE r.created < ? AND COALESCE(o.state,'') NOT IN ('approved','claimed')",
                    (cutoff,),
                )
            ]
            for run_id in ids:
                for table in ("verifications", "transitions", "operations", "runs"):
                    db.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))
        return ids
