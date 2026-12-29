"""Private evidence store. The export is a claim, never its own authority."""

from __future__ import annotations

import secrets
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from releasepilot.engine.evidence import decode
from releasepilot.engine.permissions import Grant, digest
from releasepilot.engine.spec import Sha256, load
from releasepilot.files import save
from releasepilot.planning.contracts import Strict, bind, compile_catalog, ensure, public_pin
from releasepilot.planning.execution import Outcome
from releasepilot.semantic.ledger import Budget, Ledger
from scripts.p311_protocol import (
    Batch,
    Case,
    Decision,
    Operator,
    Slot,
    budget,
    check,
    consent,
    roster,
    schedule,
    static,
)


class Proof(Strict):
    catalog: Sha256
    request: Sha256
    permit: Sha256 | None
    decision: Decision | None
    original: Outcome | None
    observed: Outcome | None
    projection: Sha256 | None
    journal: Sha256


def read(db: Path, query: str) -> list[tuple[Any, ...]]:
    ensure(db.resolve() == db and db.is_file() and db.stat().st_nlink == 1, "evidence_path")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(query).fetchall()


def storage(folder: Path, case: Case) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    db = folder / "data/records.sqlite"
    if case.oracle == "registration":
        return read(db, "SELECT * FROM places"), read(db, "SELECT * FROM entries")
    return read(db, "SELECT * FROM prints"), []


def physical(
    folder: Path, case: Case, scenario: str | None, key: str | None, projection: str | None
) -> dict[str, Any]:
    main, events = storage(folder, case)
    ok = linked = ack = False
    if scenario and key and main:
        sc = load(folder / "profile.json").scenario(scenario)
        assert sc.mutation and sc.mutation.proof
        field = "course" if case.oracle == "registration" else "edition"
        ok = all(
            ticket == sc.inputs["ticket"]
            and value == sc.mutation.payload[field]
            and state == sc.mutation.proof.invariants["state"]
            and type(stamp) is int
            for _, ticket, value, state, stamp in main
        )
        linked = all(row[0] == key for row in main) and all(
            any(e == (ticket, token, stamp) for token, ticket, _, _, stamp in main) for e in events
        )
        token, ticket, value, state, stamp = main[0]
        ack = projection == digest(
            {"token": token, "ticket": ticket, field: value, "state": state, "received": stamp}
        )
    return dict(primary=len(main), secondary=len(events), fields_match=ok, correlated=linked, receipt=ack)


def journal(folder: Path, case: Case) -> str:
    engine = folder / "state/engine.sqlite"
    rows = [
        read(engine, "SELECT * FROM " + t + " ORDER BY rowid")
        for t in ("runs", "permissions", "business", "business_events", "verifications")
    ]
    return digest(
        [*rows, read(folder / "state/planning.sqlite", "SELECT * FROM decisions"), storage(folder, case)]
    )


def provision(root: Path, b: Budget) -> tuple[Ledger, Batch]:
    ensure(root.is_absolute() and root.resolve() == root and check() == b.freeze, "root")
    root.mkdir(mode=0o700)
    book = Ledger.provision(root / "authority", b)
    batch = Batch(run=secrets.token_hex(32), freeze=b.freeze, slots=schedule(roster()))
    with book.tx() as db:
        db.execute("CREATE TABLE session(run TEXT PRIMARY KEY,location TEXT,freeze TEXT)")
        db.execute("INSERT INTO session VALUES(?,?,?)", (batch.run, digest(str(root)), b.freeze))
        db.execute("CREATE TABLE claims(arm TEXT,slot TEXT,body TEXT,proof TEXT,PRIMARY KEY(arm,slot))")
        db.executemany(
            "INSERT INTO claims VALUES(?,?,?,NULL)",
            [(s.arm, s.key, s.model_dump_json()) for s in batch.slots],
        )
    save(root / "batch.json", batch.model_dump(mode="json"))
    return book, batch


def seal(batch: Batch, slot: Slot, p: Proof) -> str:
    return digest(
        [
            batch.run,
            batch.freeze,
            slot.model_dump(mode="json", exclude={"receipt"}),
            p.model_dump(mode="json"),
        ]
    )


def record(book: Ledger, batch: Batch, index: int, new: Slot, proof: Proof | None = None) -> Batch:
    old = batch.slots[index]
    ensure(
        old.arm != "C-live"
        and (new.arm, new.key, new.group) == (old.arm, old.key, old.group)
        and (
            (old.state == "unrun" and new.state == "pending")
            or (old.state == "pending" and new.state in {"complete", "withheld", "uncertain", "incomplete"})
        )
        and (proof is not None) == (new.state in {"complete", "withheld"}),
        "illegal_transition",
    )
    if proof:
        new = new.model_copy(update=dict(receipt=seal(batch, new, proof)))
    with book.tx() as db:
        ensure(read_session(db, book.file.parent.parent, batch), "wrong_authority")
        updated = db.execute(
            "UPDATE claims SET body=?,proof=? WHERE arm=? AND slot=? AND body=? AND proof IS NULL",
            (
                new.model_dump_json(),
                proof.model_dump_json() if proof else None,
                new.arm,
                new.key,
                old.model_dump_json(),
            ),
        )
        ensure(updated.rowcount == 1, "claim_consumed")
    batch = batch.model_copy(update={"slots": (*batch.slots[:index], new, *batch.slots[index + 1 :])})
    save(book.file.parent.parent / "batch.json", batch.model_dump(mode="json"))
    return batch


def read_session(db: sqlite3.Connection, root: Path, batch: Batch) -> bool:
    return db.execute("SELECT * FROM session").fetchall() == [(batch.run, digest(str(root)), batch.freeze)]


def verify(folder: Path, case: Case, s: Slot, p: Proof, b: Budget) -> None:
    path = folder / "profile.json"
    target = load(path)
    _, template = static(case)
    c = compile_catalog(target, template.scope)
    ensure(
        c.entries == template.entries
        and p.catalog == c.pin
        and p.request == public_pin(c, case.goal)
        and journal(folder, case) == p.journal,
        "evidence_changed",
    )
    r = s.result
    if not r:
        raise ValueError("missing result")
    expected = consent(c, case, b).pin if s.arm == "C-controlled" and case.key in b.rows else None
    ensure(
        p.permit == expected and bool(r.advice) == bool(expected) and all(x.simulated for x in r.advice),
        "adapter_mismatch",
    )
    engine = folder / "state/engine.sqlite"
    grants = read(engine, "SELECT id,operation_id,body,bound,spent FROM permissions")
    runs = read(engine, "SELECT run_id,scenario_id FROM runs")
    ops = read(engine, "SELECT run_id,operation_id,permission_id,key FROM business")
    reviews = read(
        folder / "state/planning.sqlite", "SELECT request,pin,status,operation,outcome FROM decisions"
    )
    intents = read(engine, "SELECT run_id FROM business_events WHERE state='dispatch_intent'")
    key = None
    if r.selected:
        proposal = bind(c, case.goal, r.selected)
        ensure(
            p.decision is not None
            and p.decision.pin == proposal.pin
            and p.decision.authority + "_review" in r.ms
            and len(reviews) == 1,
            "approval_mismatch",
        )
        assert p.decision
        request, pin, status, op, body = reviews[0]
        ensure((request, pin) == (p.request, proposal.pin), "desk_mismatch")
        policy = Operator(case, c)
        if p.decision.action == "accept":
            ensure(
                not policy.withheld
                and r.selected in policy.allowed
                and status == "started"
                and r.decision == "approved"
                and len(grants) == 1,
                "grant_missing",
            )
            if not p.original or not p.observed:
                raise ValueError("missing observation")
            run = str(p.original.run)
            ensure(
                Outcome.model_validate_json((folder / "original.json").read_bytes()) == p.original
                and r.evidence == digest(p.original.model_dump(mode="json")),
                "original_changed",
            )
            gid, operation, raw, bound, spent = grants[0]
            grant = Grant.model_validate_json(raw)
            grant.validate_binding(target, target.scenario(r.selected), {"SYNTH": str(folder / "data")})
            key = grant.key
            ensure(
                (gid, operation, bound) == (grant.grant_id, grant.operation_id, run)
                and op == operation
                and spent
                and ops == [(run, operation, gid, key)]
                and runs == [(run, r.selected)]
                and intents == [(run,)]
                and r.dispatches == p.original.writes == 1
                and p.observed.run == p.original.run
                and Outcome.model_validate_json(body) == p.observed
                and r.verdict == p.original.historical == p.observed.historical
                and r.observation == p.observed.original,
                "run_mismatch",
            )
        else:
            ensure(
                status == "rejected" and op is None and body is None and r.decision == "withheld",
                "not_rejected",
            )
    else:
        ensure(not reviews and not p.decision, "unexpected_review")
    if not key:
        ensure(not (folder / "original.json").exists(), "extra_original")
        ensure(
            not (
                ops
                or grants
                or intents
                or runs
                or p.original
                or p.observed
                or r.attempts
                or r.dispatches
                or r.verdict
                or p.projection
            ),
            "unexpected_operation",
        )
    ensure(
        all(getattr(r, k) == v for k, v in physical(folder, case, r.selected, key, p.projection).items()),
        "oracle_mismatch",
    )


async def ingest(root: Path, submitted: Path) -> Batch:
    b = await budget()
    ensure(
        root.is_absolute() and root.resolve() == root and submitted.stat().st_size <= 1024**2, "unsafe_input"
    )
    data = submitted.read_bytes()
    decode(data)
    batch = Batch.model_validate_json(data)
    rows = roster()
    order = schedule(rows)
    cases = {x.key: x for x in rows.rows}
    ensure(batch.freeze == b.freeze and len(batch.slots) == len(order), "schedule_mismatch")
    book = Ledger(root / "authority", b)
    with book.tx() as db:
        ensure(read_session(db, root, batch), "cross_run")
        claims = db.execute("SELECT body,proof FROM claims ORDER BY rowid").fetchall()
        reservations = {k: (pin, state) for k, pin, state in db.execute("SELECT * FROM reservations")}
        attempts = db.execute("SELECT slot,n,acknowledged,tokens FROM attempts ORDER BY slot,n").fetchall()
    used = set()
    generations = set()
    operations = set()
    for s, expected, (raw, proof) in zip(batch.slots, order, claims, strict=True):
        ensure(
            (s.arm, s.key, s.group) == (expected.arm, expected.key, expected.group)
            and s == Slot.model_validate_json(raw),
            "submitted_mismatch",
        )
        if s.arm == "C-live":
            ensure(s == expected and proof is None, "live_evidence_disabled")
            continue
        if s.state not in {"complete", "withheld"}:
            ensure(not s.result and not s.receipt and not proof, "unsealed_claim")
            if s.state != "unrun" and s.arm == "C-controlled" and s.key in reservations:
                used.add(s.key)
            continue
        p = Proof.model_validate_json(proof)
        ensure(
            s.result is not None
            and s.receipt == seal(batch, s, p)
            and (s.state == "withheld") == (s.result.decision == "withheld"),
            "unverified_claim",
        )
        assert s.result
        ensure(p.catalog not in generations, "reused_generation")
        generations.add(p.catalog)
        if p.original:
            ensure(p.original.run not in operations, "reused_operation")
            operations.add(p.original.run)
        if p.permit:
            used.add(s.key)
            ensure(
                reservations.get(s.key) == (p.permit, "closed")
                and [a for a in attempts if a[0] == s.key]
                == [(s.key, i, 1, event.total_tokens) for i, event in enumerate(s.result.advice, 1)],
                "accounting_mismatch",
            )
        verify(root / s.arm / s.key, cases[s.key], s, p, b)
    expected_paths = {root / s.arm / s.key for s in batch.slots if s.state != "unrun"}
    actual_paths = {d for a in root.iterdir() if a.is_dir() and a.name != "authority" for d in a.iterdir()}
    ensure(actual_paths <= expected_paths, "extra_slot")
    ensure(used == reservations.keys(), "extra_accounting")
    return batch
