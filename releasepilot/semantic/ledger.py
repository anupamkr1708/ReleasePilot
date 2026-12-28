"""One private, pre-provisioned book per approved experiment. No reset or reissue API."""

from __future__ import annotations

import os
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from pydantic import Field, model_validator

from ..engine.permissions import digest
from ..engine.spec import Identifier, Sha256
from ..planning.contracts import Strict, ensure


class Budget(Strict):
    experiment: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9._-]{0,63}$")
    freeze: Sha256
    rows: tuple[Identifier, ...] = Field(min_length=1, max_length=100)
    max_requests: int = Field(ge=1, le=200)
    per_row: int = Field(ge=1, le=2)
    output: int = Field(ge=1, le=192)
    seconds: float = Field(gt=0, le=12)

    @model_validator(mode="after")
    def check(self) -> Budget:
        if len(set(self.rows)) != len(self.rows) or self.max_requests > len(self.rows) * self.per_row:
            raise ValueError("invalid roster")
        return self

    @property
    def pin(self) -> str:
        return digest(self.model_dump(mode="json"))


class Ledger:
    """Operator controls the private root. Only one outstanding row may exist."""

    def __init__(self, root: Path, budget: Budget):
        ensure(root.is_absolute() and root.resolve() == root and root.is_dir(), "private_root")
        if sys.platform != "win32":
            ensure(root.stat().st_uid == os.getuid() and root.stat().st_mode & 0o077 == 0, "private_root")
        self.file = root / "provider.sqlite"
        self.budget = budget

    @classmethod
    def provision(cls, root: Path, budget: Budget) -> Ledger:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        book = cls(root, budget)
        os.close(os.open(book.file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with closing(sqlite3.connect(book.file)) as db, db:
            db.executescript("""
            CREATE TABLE seal(pin TEXT PRIMARY KEY);
            CREATE TABLE reservations(slot TEXT PRIMARY KEY, approval TEXT UNIQUE NOT NULL,
              state TEXT NOT NULL CHECK(state IN ('reserved','intent','repair','closed','halt','retired')));
            CREATE TABLE attempts(slot TEXT REFERENCES reservations(slot), n INTEGER CHECK(n IN (1,2)),
              acknowledged INTEGER NOT NULL DEFAULT 0 CHECK(acknowledged IN (0,1)),
              tokens INTEGER CHECK(tokens>0), PRIMARY KEY(slot,n));
            """)
            db.execute("INSERT INTO seal VALUES (?)", (budget.pin,))
        return book

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        ensure(
            self.file.resolve() == self.file and self.file.is_file() and self.file.stat().st_nlink == 1,
            "missing_book",
        )
        if sys.platform != "win32":
            ensure(
                self.file.stat().st_uid == os.getuid() and self.file.stat().st_mode & 0o077 == 0,
                "private_file",
            )
        with closing(sqlite3.connect(self.file.as_uri() + "?mode=rw", uri=True, timeout=0.5)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            ensure(
                db.execute("SELECT pin FROM seal").fetchall() == [(self.budget.pin,)]
                and db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                and not db.execute("PRAGMA foreign_key_check").fetchall(),
                "book_mismatch",
            )
            for key, state, n, ack, known in db.execute(
                "SELECT r.slot,r.state,count(a.n),coalesce(sum(a.acknowledged),0),count(a.tokens) "
                "FROM reservations r LEFT JOIN attempts a USING(slot) GROUP BY r.slot"
            ):
                ensure(
                    key in self.budget.rows
                    and n <= self.budget.per_row
                    and known <= ack <= n
                    and (
                        state in {"halt", "retired"}
                        or (state == "reserved" and n == 0)
                        or (state == "intent" and known == ack == n - 1)
                        or (state == "repair" and n == known == ack == 1)
                        or (state == "closed" and 0 < n == known == ack)
                    ),
                    "invalid_account",
                )
            yield db

    def reserve(self, key: str, approval: str) -> None:
        ensure(key in self.budget.rows, "unknown_slot")
        with self.tx() as db:
            used, busy = db.execute(
                "SELECT count(*),count(*) FILTER(WHERE state!='closed') FROM reservations"
            ).fetchone()
            ensure(
                not busy and (used + 1) * self.budget.per_row <= self.budget.max_requests, "accounting_stop"
            )
            ensure(
                db.execute(
                    "INSERT OR IGNORE INTO reservations VALUES (?,?,'reserved')", (key, approval)
                ).rowcount
                == 1,
                "duplicate_slot",
            )

    def intent(self, key: str, approval: str, number: int) -> None:
        ensure(1 <= number <= self.budget.per_row, "request_limit")
        with self.tx() as db:
            ensure(
                db.execute("SELECT count(*) FROM attempts").fetchone()[0] < self.budget.max_requests,
                "experiment_limit",
            )
            prior = "reserved" if number == 1 else "repair"
            ensure(
                db.execute(
                    "UPDATE reservations SET state='intent' WHERE slot=? AND approval=? AND state=?",
                    (key, approval, prior),
                ).rowcount
                == 1,
                "intent_denied",
            )
            db.execute("INSERT INTO attempts(slot,n) VALUES (?,?)", (key, number))

    def acknowledge(self, key: str, number: int, tokens: int | None, *, repair: bool = False) -> None:
        ensure(tokens is None or (type(tokens) is int and 0 < tokens < 2**63), "usage_invalid")
        ensure(not repair or (tokens is not None and number < self.budget.per_row), "repair_denied")
        state = "halt" if tokens is None else "repair" if repair else "closed"
        with self.tx() as db:
            ensure(
                db.execute(
                    "UPDATE attempts SET acknowledged=1,tokens=? WHERE slot=? AND n=? AND acknowledged=0",
                    (tokens, key, number),
                ).rowcount
                == 1,
                "ack_denied",
            )
            ensure(
                db.execute(
                    "UPDATE reservations SET state=? WHERE slot=? AND state='intent'", (state, key)
                ).rowcount
                == 1,
                "ack_denied",
            )

    def retire(self, key: str) -> None:
        """Manual reconciliation preserves uncertainty and permanently closes this experiment."""
        with self.tx() as db:
            ensure(
                db.execute(
                    "UPDATE reservations SET state='retired' WHERE slot=? AND state IN "
                    "('reserved','repair','intent','halt')",
                    (key,),
                ).rowcount
                == 1,
                "nothing_pending",
            )

    def audit(self) -> dict[str, int | None]:
        with self.tx() as db:
            rows, blocked = db.execute(
                "SELECT count(*),count(*) FILTER(WHERE state!='closed') FROM reservations"
            ).fetchone()
            n, ack, known, total = db.execute(
                "SELECT count(*),coalesce(sum(acknowledged),0),count(tokens),sum(tokens) FROM attempts"
            ).fetchone()
            return dict(
                reservations=rows,
                reserved_requests=rows * self.budget.per_row,
                attempts=n,
                acknowledged=ack,
                uncertain=n - ack,
                unknown_usage=n - known,
                measured_tokens=total,
                blocked=blocked,
                cost=None,
            )
