"""One SQLite database holds runs, the operation state machine and verifications.

There is a single source of truth, so there is no checkpoint/ledger split to reconcile:
reports on disk are exports and can always be rebuilt. Every state change is a
compare-and-set on the previous state inside an immediate transaction.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from .errors import Refused
from .evidence import now
from .permissions import Grant

SCHEMA = 2
State = Literal["prepared", "dispatch_intent", "unknown", "confirmed_committed", "confirmed_not_executed"]
JOURNAL = """
CREATE TABLE permissions(id TEXT PRIMARY KEY,operation_id TEXT NOT NULL UNIQUE,body TEXT NOT NULL,
  bound TEXT UNIQUE,spent TEXT);
CREATE TABLE business(run_id TEXT PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
  operation_id TEXT NOT NULL UNIQUE REFERENCES permissions(operation_id),
  permission_id TEXT NOT NULL UNIQUE REFERENCES permissions(id),scope TEXT NOT NULL,key TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('prepared','dispatch_intent','unknown',
  'confirmed_committed','confirmed_not_executed')),created TEXT NOT NULL,
  baseline TEXT,receipt TEXT,observation TEXT,UNIQUE(scope,key));
CREATE TABLE business_events(seq INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES business(run_id) ON DELETE CASCADE,
  state TEXT NOT NULL, reason TEXT NOT NULL, at TEXT NOT NULL);
"""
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
            if version in (0, 1):
                for table in ("runs", "operations", "transitions", "verifications"):
                    if not db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                    ).fetchone():
                        raise Refused("unknown_database", "incomplete v1 schema")
                for statement in JOURNAL.split(";"):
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
            db.execute("PRAGMA synchronous = FULL")
            if db.execute("PRAGMA journal_mode").fetchone()[0] not in {
                "wal",
                "delete",
                "truncate",
                "persist",
            }:
                raise Refused("unsafe_journal", "a durable SQLite journal is required")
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

    def issue(self, grant: Grant) -> None:
        """Only the trusted fixture operator or a reviewed observation adapter calls this."""
        if not isinstance(grant, Grant):
            raise Refused("wrong_authority", "expected a business operation grant")
        with self.transaction() as db:
            grant.check_time()
            db.execute(
                "INSERT INTO permissions VALUES (?, ?, ?, NULL, NULL)",
                (grant.grant_id, grant.operation_id, grant.model_dump_json()),
            )

    def prepare(
        self, grant_id: str, record: dict[str, Any], path: Path, validate: Callable[[Grant], None]
    ) -> Grant:
        run_id = record["run_id"]
        with self.transaction() as db:
            row = db.execute(
                "SELECT body FROM permissions WHERE id=? AND bound IS NULL", (grant_id,)
            ).fetchone()
            if row is None:
                raise Refused("grant_required", "a fresh operator permission is required")
            grant = Grant.model_validate_json(row[0])
            if grant.grant_id != grant_id:
                raise Refused("binding_changed", "the permission identity differs")
        validate(grant)
        with self.transaction() as db:
            grant.check_time()
            bound = db.execute(
                "UPDATE permissions SET bound=? WHERE id=? AND bound IS NULL AND body=?",
                (run_id, grant_id, grant.model_dump_json()),
            )
            if bound.rowcount != 1:
                raise Refused("grant_required", "permission no longer available")
            record.update(correlation_id=grant.key, operation_id=grant.operation_id)
            db.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?)",
                (run_id, grant.target, grant.scenario, str(path), time.time(), json.dumps(record)),
            )
            db.execute(
                "INSERT INTO business VALUES (?,?,?,?,?, 'prepared', ?, NULL, NULL, NULL)",
                (run_id, grant.operation_id, grant_id, grant.scope, grant.key, now()),
            )
            self._event(db, run_id, "prepared", "bound")
        return grant

    @staticmethod
    def _event(db: sqlite3.Connection, run_id: str, state: State, reason: str) -> None:
        db.execute(
            "INSERT INTO business_events(run_id,state,reason,at) VALUES (?,?,?,?)",
            (run_id, state, reason, now()),
        )

    def dispatch(
        self, run_id: str, grant: Grant, baseline: dict[str, Any], validate: Callable[[Grant], None]
    ) -> None:
        validate(grant)
        with self.transaction() as db:
            grant.check_time()
            claimed = db.execute(
                "UPDATE permissions SET spent=? WHERE id=? AND bound=? AND spent IS NULL AND body=?",
                (now(), grant.grant_id, run_id, grant.model_dump_json()),
            )
            if grant.effect != "test_write" or claimed.rowcount != 1:
                raise Refused("grant_spent", "permission is not available")
            changed = db.execute(
                "UPDATE business SET state='dispatch_intent', baseline=? WHERE run_id=? "
                "AND state='prepared' AND operation_id=?",
                (json.dumps(baseline), run_id, grant.operation_id),
            )
            if changed.rowcount != 1:
                raise Refused("state_conflict", "the operation was already claimed")
            self._event(db, run_id, "dispatch_intent", "claimed")

    def finish(self, record: dict[str, Any], committed: bool) -> None:
        run_id = record["run_id"]
        with self.transaction() as db:
            state = db.execute("SELECT state FROM business WHERE run_id=?", (run_id,)).fetchone()[0]
            final: State
            if state == "prepared":
                final = "confirmed_not_executed"
            elif state == "dispatch_intent":
                final = "confirmed_committed" if committed else "unknown"
            else:
                raise Refused("state_conflict", "initial receipt already recorded")
            receipt = {
                k: record[k] for k in ("verdict", "reason_code", "writes_dispatched", "write_uncertain")
            }
            db.execute(
                "UPDATE business SET state=?,receipt=? WHERE run_id=? AND state=?",
                (final, json.dumps(receipt), run_id, state),
            )
            db.execute("UPDATE runs SET record=? WHERE run_id=?", (json.dumps(record), run_id))
            self._event(db, run_id, final, record["reason_code"])

    def pending(self) -> list[str]:
        with self.transaction() as db:
            return [
                r[0]
                for r in db.execute(
                    "SELECT run_id FROM business WHERE state IN "
                    "('prepared','dispatch_intent','unknown') ORDER BY created"
                )
            ]

    def business(self, run_id: str) -> dict[str, Any] | None:
        with self.transaction() as db:
            row = db.execute(
                "SELECT b.*,p.body,p.spent FROM business b JOIN permissions p "
                "ON p.id=b.permission_id AND p.bound=b.run_id WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if not row:
                return None
            events = [
                dict(r)
                for r in db.execute("SELECT * FROM business_events WHERE run_id=? ORDER BY seq", (run_id,))
            ]
        data = dict(row)
        data["grant"] = Grant.model_validate_json(data.pop("body"))
        for field in ("baseline", "receipt", "observation"):
            data[field] = json.loads(data[field]) if data[field] else None
        return {**data, "events": events}

    def observe(self, run_id: str, expected: State, result: dict[str, Any]) -> None:
        """Called under the same exclusive run lock used throughout the original dispatch."""
        final: State = expected
        if expected == "prepared":
            final = "confirmed_not_executed"
        elif expected in {"dispatch_intent", "unknown"}:
            final = "confirmed_committed" if result["committed"] else "unknown"
        body = json.dumps(result)
        with self.transaction() as db:
            changed = db.execute(
                "UPDATE business SET state=?,observation=? WHERE run_id=? AND state=?",
                (final, body, run_id, expected),
            )
            if changed.rowcount != 1:
                raise Refused("state_conflict", "concurrent observation")
            db.execute("INSERT INTO verifications(run_id,body) VALUES (?,?)", (run_id, body))
            self._event(db, run_id, final, result["reason_code"])

    def propose(self, run_id: str, operation: dict[str, Any] | None, unavailable: str | None) -> None:
        with self.transaction() as db:
            row = db.execute("SELECT record FROM runs WHERE run_id=?", (run_id,)).fetchone()
            record = json.loads(row[0])
            record["proposal_unavailable"] = unavailable if record["verdict"] != "pass" else None
            if operation and record["incident"]:
                record["incident"]["actionable"] = True
            db.execute("UPDATE runs SET record=? WHERE run_id=?", (json.dumps(record), run_id))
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
    def _log(
        db: sqlite3.Connection, run_id: str, before: str | None, after: str, at: str | None = None
    ) -> None:
        db.execute(
            "INSERT INTO transitions(run_id, from_state, to_state, at) VALUES (?,?,?,?)",
            (run_id, before, after, at or now()),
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
        # A decision is effective only after the write lock is ours.
        with self.transaction() as db:
            clock = time.time()
            at = datetime.fromtimestamp(clock, UTC).isoformat()
            guarded = unexpired or new in {"approved", "claimed"}
            expired = (
                guarded
                and db.execute(
                    "SELECT 1 FROM operations WHERE run_id=? AND state=? AND expires<=?",
                    (run_id, expected, clock),
                ).fetchone()
                is not None
            )
            final = "expired" if expired else new
            sets = ["state=?"]
            values: list[Any] = [final]
            if decided_by is not None and not expired:
                sets.extend(("decided_at=?", "decided_by=?"))
                values.extend((at, decided_by))
            if receipt is not None:
                sets.append("receipt=?")
                values.append(json.dumps({**receipt, "at": at}))
            where = "run_id=? AND state=?"
            values.extend((run_id, expected))
            if guarded:
                where += " AND expires<=?" if expired else " AND expires>?"
                values.append(clock)
            changed = db.execute(f"UPDATE operations SET {', '.join(sets)} WHERE {where}", values)
            if changed.rowcount != 1:
                raise Refused("state_conflict", "the operation is no longer eligible")
            self._log(db, run_id, expected, final, at)
        if expired:
            raise Refused("approval_expired", "permission expired before the transition")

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
                    "WHERE NOT EXISTS (SELECT 1 FROM business b WHERE b.run_id=r.run_id "
                    "AND b.state IN ('prepared','dispatch_intent','unknown')) AND r.created < ? "
                    "AND COALESCE(o.state,'') NOT IN ('approved','claimed')",
                    (cutoff,),
                )
            ]
            for run_id in ids:
                for table in ("verifications", "transitions", "operations", "runs"):
                    db.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))
        return ids
